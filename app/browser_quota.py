"""Database CAS admission; expired leases remain occupied until browser cleanup is confirmed."""

from __future__ import annotations

import asyncio
import os
import logging
import socket
import time
import uuid
from contextvars import ContextVar
from datetime import UTC

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from fastapi import HTTPException

from app.config import get_settings
from app.db import db_session
from app.models import BrowserPool
from app.telemetry import traced


class BrowserQuotaError(Exception):
    pass


_browsers: ContextVar[list | None] = ContextVar("quota_browsers", default=None)


def track_browser(browser):
    from app.account_leases import tracked_browsers
    from app.cancellation import ensure_open, tracked_browsers as cancellation_browsers

    ensure_open()
    owned = _browsers.get()
    account_owned = tracked_browsers()
    cancel_owned = cancellation_browsers()
    if owned is not None or account_owned is not None or cancel_owned is not None:
        profile_dir = getattr(getattr(browser, "browser_profile", None), "user_data_dir", None)
        item = {"browser": browser, "processes": [], "profile_dir": str(profile_dir) if profile_dir else None}
        if owned is not None:
            owned.append(item)
        if account_owned is not None:
            account_owned.append(item)
        if cancel_owned is not None:
            cancel_owned.append(item)


def remember_process(browser):
    """Capture process identities before browser-use resets its watchdog (pinned 0.13.x)."""
    from app.account_leases import tracked_browsers
    from app.cancellation import tracked_browsers as cancellation_browsers

    owned = list(_browsers.get() or [])
    for item in [*(tracked_browsers() or []), *(cancellation_browsers() or [])]:
        if not any(existing is item for existing in owned):
            owned.append(item)
    for item in owned:
        if item["browser"] is not browser:
            continue
        import psutil

        profile_dir = getattr(getattr(browser, "browser_profile", None), "user_data_dir", None)
        if profile_dir:
            item["profile_dir"] = str(profile_dir)
        process = getattr(getattr(browser, "_local_browser_watchdog", None), "_subprocess", None)
        processes = [process] if process is not None else []
        # During launch cancellation the watchdog may not yet have published its Process.
        if not processes and item["profile_dir"]:
            for candidate in psutil.process_iter(["cmdline"]):
                try:
                    if f'--user-data-dir={item["profile_dir"]}' in (candidate.info["cmdline"] or []):
                        processes.append(candidate)
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
        for process in processes:
            try:
                item["processes"].extend(p for p in [process, *process.children(recursive=True)]
                                         if p not in item["processes"])
            except psutil.NoSuchProcess:
                pass


async def confirm_processes_stopped(processes):
    import psutil

    def alive(process):
        try:
            return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            return False

    for process in processes:
        if alive(process):
            try:
                process.kill()
            except psutil.NoSuchProcess:
                pass
    end = time.monotonic() + get_settings().browser_cleanup_timeout_s
    while any(alive(process) for process in processes):
        if time.monotonic() >= end:
            raise BrowserQuotaError("browser_cleanup_unconfirmed")
        await asyncio.sleep(0.1)


async def _change(action, token=None):
    from app.execution_timeline import emit

    started = time.monotonic()
    emit("lease_db_start", action=action, owner_token=token)
    try:
        return await asyncio.wait_for(_change_impl(action, token), timeout=get_settings().browser_heartbeat_s)
    except (BrowserQuotaError, HTTPException):
        raise
    except Exception as exc:
        logging.getLogger(__name__).warning("Browser quota %s failed (%s)", action, type(exc).__name__)
        raise BrowserQuotaError("browser_quota_store_unavailable") from None
    finally:
        emit("lease_db_end", action=action, owner_token=token, duration_ms=round((time.monotonic()-started)*1000, 3))


async def _change_impl(action, token=None):
    from app.execution_timeline import emit

    settings = get_settings()
    for _ in range(20):
        try:
            async with db_session() as session:
                row = await session.get(BrowserPool, 1)
                emit("lease_row_read", action=action, owner_token=token)
                if row is None:
                    session.add(BrowserPool(id=1, capacity=settings.max_global_concurrency,
                                            revision=0, leases={}))
                    await session.flush()
                    continue
                from app.capacity import transition

                policy = await transition(session, row, action, token)
                emit("lease_policy_read", action=action, owner_token=token)
                if settings.max_global_concurrency < 1:
                    raise BrowserQuotaError("browser_quota_configuration_mismatch")
                if policy is None and row.capacity != settings.max_global_concurrency and row.leases and action in ("acquire", "renew"):
                    raise BrowserQuotaError("browser_quota_configuration_mismatch")
                capacity = (settings.max_global_concurrency if policy is None and not row.leases and action == "acquire"
                            else row.capacity)
                now = (await session.execute(select(func.current_timestamp()))).scalar_one()
                now = now.replace(tzinfo=UTC).timestamp()
                leases = {key: dict(value) for key, value in row.leases.items()}
                for value in leases.values():
                    if value["expires_at"] <= now:
                        value["state"] = "quarantined"
                answer = None
                if action == "acquire" and len(leases) < capacity and not (policy and policy["draining"]):
                    leases[token] = {"owner": f"{socket.gethostname()}:{os.getpid()}",
                                     "expires_at": now + settings.browser_lease_ttl_s,
                                     "state": "active"}
                    answer = token
                elif action == "renew":
                    if token not in leases or leases[token]["state"] != "active":
                        raise BrowserQuotaError("browser_lease_lost")
                    leases[token]["expires_at"] = now + settings.browser_lease_ttl_s
                    answer = True
                elif action == "release":
                    answer = leases.pop(token, None) is not None
                    if policy and not leases:
                        row.leases = leases
                        policy = await transition(session, row, "release")
                        capacity = row.capacity
                elif action == "quarantine" and token in leases:
                    leases[token]["state"] = "quarantined"
                elif action == "inspect":
                    answer = {"capacity": row.capacity, "used": len(leases),
                              "quarantined": sum(v["state"] == "quarantined" for v in leases.values()),
                              "leases": [{"lease_id": key, **value} for key, value in leases.items()]}
                    if policy:
                        answer["management"] = policy
                changed = await session.execute(update(BrowserPool).where(
                    BrowserPool.id == 1, BrowserPool.revision == row.revision
                ).values(leases=leases, revision=row.revision + 1, capacity=capacity))
                emit("lease_cas_done", action=action, owner_token=token, updated=changed.rowcount == 1)
                if changed.rowcount == 1:
                    return answer
                await session.rollback()
        except IntegrityError:
            pass
        await asyncio.sleep(0.01)
    raise BrowserQuotaError("browser_quota_contention")


async def inspect_pool():
    return await _change("inspect")


@traced("browser_wait", flush=False)
async def acquire(should_abort=None):
    settings = get_settings()
    token = uuid.uuid4().hex
    deadline = time.monotonic() + settings.browser_quota_wait_s
    while True:
        from app.cancellation import checkpoint

        await checkpoint()
        if should_abort is not None and await should_abort():
            raise BrowserQuotaError("browser_admission_cancelled")
        if await _change("acquire", token):
            return token
        if time.monotonic() >= deadline:
            raise BrowserQuotaError("browser_quota_wait_timeout")
        await asyncio.sleep(min(0.2, max(0, deadline - time.monotonic())))


async def supervised(operation, *, should_abort=None):
    """Keep the slot until the child task is stopped AND each registered browser is killed."""
    settings = get_settings()
    if not (settings.enable_browser_quota or settings.enable_capacity_management):
        return await operation()
    if settings.browser_heartbeat_s * 3 >= settings.browser_lease_ttl_s:
        raise BrowserQuotaError("browser_quota_invalid_heartbeat")
    token = await acquire(should_abort)
    from app.execution_timeline import emit, monitor_loop
    import threading

    emit("lease_acquired", owner_token=token, ttl_s=settings.browser_lease_ttl_s)
    monitor_stop = threading.Event()
    monitor = asyncio.create_task(monitor_loop(monitor_stop)) if os.environ.get("EXECUTION_TIMELINE_DIR") else None
    owned = []
    context_token = _browsers.set(owned)
    child = None
    heartbeat = None
    cleanup_ok = False

    async def renew():
        while True:
            due = time.monotonic() + settings.browser_heartbeat_s
            await asyncio.sleep(settings.browser_heartbeat_s)
            emit("renew_scheduled", owner_token=token, lag_ms=round(max(0, time.monotonic()-due)*1000, 3))
            for item in owned:
                remember_process(item["browser"])
            await asyncio.wait_for(_change("renew", token), timeout=settings.browser_heartbeat_s)
            emit("renew_completed", owner_token=token)

    try:
        child = asyncio.create_task(operation())
        heartbeat = asyncio.create_task(renew())
        done, _ = await asyncio.wait([child, heartbeat], return_when=asyncio.FIRST_COMPLETED)
        if heartbeat in done:
            # Infrastructure errors are deliberately not copied into user-visible output.
            heartbeat.exception()
            raise BrowserQuotaError("browser_lease_lost")
        return await child
    finally:
        emit("cleanup_start", owner_token=token)
        try:
            if child is not None and not child.done():
                child.cancel()
                await asyncio.wait([child], timeout=settings.browser_cleanup_timeout_s)
                if child.done():
                    await asyncio.gather(child, return_exceptions=True)
            # Keep renewing while cleanup runs. A failed cleanup must never free a slot.
            cleanup_ok = child is None or child.done()
            for item in owned:
                try:
                    browser = item["browser"]
                    remember_process(browser)
                    await asyncio.wait_for(browser.kill(), timeout=settings.browser_cleanup_timeout_s)
                    await confirm_processes_stopped(item["processes"])
                except (Exception, asyncio.CancelledError):
                    cleanup_ok = False
            if cleanup_ok:
                await _change("release", token)
                emit("cleanup_confirmed", owner_token=token)
            else:
                await _change("quarantine", token)
                emit("cleanup_unconfirmed", owner_token=token)
                raise BrowserQuotaError("browser_cleanup_unconfirmed")
        finally:
            if heartbeat is not None:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
            _browsers.reset(context_token)
            if monitor is not None:
                monitor.cancel()
                await asyncio.gather(monitor, return_exceptions=True)
