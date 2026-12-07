"""B07 owned, renewable account leases with conservative browser cleanup.

Expiry quarantines ownership instead of silently allowing concurrent writes.
Identities are hashes of canonical origin and normalized username; None is site-wide.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import socket
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC
from urllib.parse import urlsplit

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from app.config import get_settings
from app.telemetry import traced
from app.db import db_session
from app.models import AccountLeasePool


class AccountLeaseError(Exception):
    """Only fixed safe codes cross this boundary."""


@dataclass
class Scope:
    handles: list = field(default_factory=list)
    browsers: list = field(default_factory=list)
    run_id: int | None = None
    case_id: int | None = None
    should_abort: object = None


_scope: ContextVar[Scope | None] = ContextVar("account_lease_scope", default=None)


def tracked_browsers():
    scope = _scope.get()
    return scope.browsers if scope is not None else None


def identity(base_url, username=None):
    try:
        parts = urlsplit(base_url or "")
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ValueError()
        port = parts.port or (443 if parts.scheme == "https" else 80)
        origin = f"{parts.scheme}://{parts.hostname.lower()}:{port}"
    except ValueError:
        raise AccountLeaseError("ACCOUNT_IDENTITY_INVALID") from None
    site = hashlib.sha256(origin.encode()).hexdigest()
    user = username.strip().casefold() if username else None
    account = hashlib.sha256((origin + "\0" + user).encode()).hexdigest() if user else None
    return site, account


async def change(action, site, token=None, account=None):
    try:
        return await asyncio.wait_for(_change(action, site, token, account),
                                      timeout=get_settings().account_heartbeat_s)
    except AccountLeaseError:
        raise
    except Exception:
        raise AccountLeaseError("ACCOUNT_LEASE_STORE_UNAVAILABLE") from None


async def _change(action, site, token=None, account=None):
    for _ in range(30):
        try:
            async with db_session() as s:
                row = await s.get(AccountLeasePool, site)
                if row is None:
                    if action != "acquire":
                        raise AccountLeaseError("ACCOUNT_LEASE_LOST")
                    s.add(AccountLeasePool(site=site, revision=0, leases={}))
                    await s.flush()
                    continue
                now = (await s.scalar(select(func.current_timestamp()))).replace(tzinfo=UTC).timestamp()
                leases = {key: dict(value) for key, value in row.leases.items()}
                for lease in leases.values():
                    if lease["expires_at"] <= now:
                        lease["state"] = "quarantined"
                result = False
                if action == "acquire":
                    conflict = any(account is None or v["account"] is None or v["account"] == account
                                   for v in leases.values())
                    if not conflict:
                        scope = _scope.get()
                        leases[token] = {"account": account, "state": "active",
                            "expires_at": now + get_settings().account_lease_ttl_s,
                            "owner": f"{socket.gethostname()}:{os.getpid()}",
                            "run_id": scope.run_id if scope else None,
                            "case_id": scope.case_id if scope else None}
                        result = True
                elif action == "renew":
                    if token not in leases or leases[token]["state"] != "active":
                        raise AccountLeaseError("ACCOUNT_LEASE_LOST")
                    leases[token]["expires_at"] = now + get_settings().account_lease_ttl_s
                    result = True
                elif action == "release":
                    # Only the UUID owner can remove its own entry, including expired entries
                    # after confirmed cleanup. A stale owner cannot remove another token.
                    result = leases.pop(token, None) is not None
                elif action == "quarantine" and token in leases:
                    leases[token]["state"] = "quarantined"
                    result = True
                elif action == "inspect":
                    result = leases
                changed = await s.execute(update(AccountLeasePool).where(
                    AccountLeasePool.site == site, AccountLeasePool.revision == row.revision
                ).values(leases=leases, revision=row.revision + 1))
                if changed.rowcount == 1:
                    return result
        except IntegrityError:
            pass
        await asyncio.sleep(.01)
    raise AccountLeaseError("ACCOUNT_LEASE_CONTENTION")


@traced("account_wait", flush=False)
async def acquire(options, *, should_abort=None):
    """Options are (caller id, base URL, username); select a free account atomically."""
    scope = _scope.get()
    if scope is None:
        raise AccountLeaseError("ACCOUNT_LEASE_SCOPE_REQUIRED")
    choices = [(cid, *identity(url, user)) for cid, url, user in options]
    should_abort = should_abort or scope.should_abort
    deadline = time.monotonic() + get_settings().account_wait_s
    token = uuid.uuid4().hex
    while True:
        from app.cancellation import checkpoint

        await checkpoint()
        if should_abort and await should_abort():
            raise AccountLeaseError("ACCOUNT_ADMISSION_CANCELLED")
        for cid, site, account in choices:
            # Login capture nested inside a case must reuse, rather than deadlock on,
            # its enclosing account lease. Unknown site-wide ownership covers any user.
            if any(s == site and (a is None or a == account) for s, _, a in scope.handles):
                return cid
            if scope.handles:
                raise AccountLeaseError("ACCOUNT_IDENTITY_MISMATCH")
            if await change("acquire", site, token, account):
                scope.handles.append((site, token, account))
                return cid
        if time.monotonic() >= deadline:
            raise AccountLeaseError("ACCOUNT_WAIT_TIMEOUT")
        await asyncio.sleep(min(.2, max(0, deadline-time.monotonic())))


async def inspect_pools():
    async with db_session() as s:
        sites = (await s.scalars(select(AccountLeasePool.site))).all()
    leases = []
    for site in sites:
        current = await change("inspect", site)
        leases.extend({"site": site, "lease_id": token, **value} for token, value in current.items())
    return {"enabled": get_settings().enable_account_leases, "used": len(leases),
            "quarantined": sum(v["state"] == "quarantined" for v in leases), "leases": leases}


async def validate_startup():
    cfg = get_settings()
    if cfg.enable_account_leases:
        if cfg.account_heartbeat_s * 3 >= cfg.account_lease_ttl_s:
            raise RuntimeError("Account heartbeat interval must be below one third of lease TTL")
    else:
        async with db_session() as s:
            rows = (await s.scalars(select(AccountLeasePool))).all()
            if any(row.leases for row in rows):
                raise RuntimeError("Drain account leases before disabling ENABLE_ACCOUNT_LEASES")


async def resolve_quarantine(site, token):
    """Offline operator tool only. Never exposed as an online reclaim API."""
    from app.attempts import interrupt_attempts
    from app.diagnosis import build_diagnosis
    from app.models import RunResult

    async with db_session() as s:
        row = await s.get(AccountLeasePool, site)
        if row is None or token not in row.leases:
            raise AccountLeaseError("ACCOUNT_LEASE_NOT_FOUND")
        current = row.leases[token]
        now = (await s.scalar(select(func.current_timestamp()))).replace(tzinfo=UTC).timestamp()
        if current["state"] != "quarantined" and current["expires_at"] > now:
            raise AccountLeaseError("ACCOUNT_LEASE_STILL_ACTIVE")
        remaining = {key: value for key, value in row.leases.items() if key != token}
        changed = await s.execute(update(AccountLeasePool).where(
            AccountLeasePool.site == site, AccountLeasePool.revision == row.revision
        ).values(leases=remaining, revision=row.revision+1))
        if changed.rowcount != 1:
            raise AccountLeaseError("ACCOUNT_LEASE_CONTENTION")
        if current.get("run_id") is not None and current.get("case_id") is not None:
            result_ids = select(RunResult.id).where(RunResult.run_id == current["run_id"],
                                                    RunResult.case_id == current["case_id"])
            await interrupt_attempts(s, result_ids, "account_owner_interrupted")
            results = (await s.scalars(select(RunResult).where(RunResult.id.in_(result_ids),
                                                              RunResult.status == "running"))).all()
            for result in results:
                result.status, result.error = "error", "ACCOUNT_PROCESS_INTERRUPTED"
                result.diagnosis = build_diagnosis(result, code=result.error)


async def supervised(operation, *, should_abort=None, run_id=None, case_id=None):
    cfg = get_settings()
    if not cfg.enable_account_leases or _scope.get() is not None:
        return await operation()
    if cfg.account_heartbeat_s * 3 >= cfg.account_lease_ttl_s:
        raise AccountLeaseError("ACCOUNT_HEARTBEAT_INVALID")
    scope = Scope(run_id=run_id, case_id=case_id, should_abort=should_abort)
    context = _scope.set(scope)
    child = heartbeat = None
    cleanup_ok = False

    async def renew():
        from app.browser_quota import remember_process

        while True:
            await asyncio.sleep(cfg.account_heartbeat_s)
            for item in scope.browsers:
                remember_process(item["browser"])
            for site, token, _ in list(scope.handles):
                await change("renew", site, token)
            if should_abort and await should_abort():
                raise AccountLeaseError("ACCOUNT_ADMISSION_CANCELLED")

    try:
        child = asyncio.create_task(operation())
        heartbeat = asyncio.create_task(renew())
        done, _ = await asyncio.wait([child, heartbeat], return_when=asyncio.FIRST_COMPLETED)
        if heartbeat in done:
            error = heartbeat.exception()
            raise (error if isinstance(error, AccountLeaseError) else AccountLeaseError("ACCOUNT_LEASE_LOST"))
        result = await child
        for site, token, _ in scope.handles:
            await change("renew", site, token)
        return result
    finally:
        try:
            if child is not None and not child.done():
                child.cancel()
                await asyncio.wait([child], timeout=cfg.browser_cleanup_timeout_s)
            if child is not None and child.done():
                await asyncio.gather(child, return_exceptions=True)
            cleanup_ok = child is None or child.done()
            from app.browser_quota import confirm_processes_stopped, remember_process

            for item in scope.browsers:
                try:
                    remember_process(item["browser"])
                    await asyncio.wait_for(item["browser"].kill(), timeout=cfg.browser_cleanup_timeout_s)
                    await confirm_processes_stopped(item["processes"])
                except (Exception, asyncio.CancelledError):
                    cleanup_ok = False
            for site, token, _ in scope.handles:
                if cleanup_ok:
                    if not await change("release", site, token):
                        raise AccountLeaseError("ACCOUNT_LEASE_LOST")
                else:
                    await change("quarantine", site, token)
            if not cleanup_ok:
                raise AccountLeaseError("ACCOUNT_CLEANUP_UNCONFIRMED")
        finally:
            if heartbeat:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
            _scope.reset(context)
