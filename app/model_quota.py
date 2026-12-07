"""B08 endpoint-wide in-flight HTTP quotas, independent of browser scheduling."""
from __future__ import annotations

import asyncio
import hashlib
import os
import socket
import time
import uuid
from datetime import UTC
from urllib.parse import urlsplit, urlunsplit

import httpx
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from app.config import get_settings
from app.db import db_session
from app.models import ModelQuotaPool
from app.telemetry import traced


class ModelQuotaError(Exception):
    def __init__(self, code, *, wait_ms=0):
        super().__init__(code)
        self.wait_ms = wait_ms


def canonical_endpoint(base_url):
    try:
        parts = urlsplit(base_url)
        if (parts.scheme not in {"http", "https"} or not parts.hostname or parts.username
                or parts.password or parts.query or parts.fragment):
            raise ValueError()
        host = parts.hostname.lower()
        if ":" in host:
            host = f"[{host}]"
        port = parts.port
        if port and port != (443 if parts.scheme == "https" else 80):
            host += f":{port}"
        return urlunsplit((parts.scheme, host, parts.path.rstrip("/"), "", ""))
    except (ValueError, TypeError):
        raise ModelQuotaError("MODEL_QUOTA_ENDPOINT_INVALID") from None


def endpoint_id(base_url):
    return hashlib.sha256(canonical_endpoint(base_url).encode()).hexdigest()


def capacity_for(base_url):
    canonical = canonical_endpoint(base_url)
    limits = {}
    for key, value in get_settings().model_quota_limits.items():
        key = canonical_endpoint(key)
        if key in limits and limits[key] != value:
            raise ModelQuotaError("MODEL_QUOTA_CONFIGURATION_MISMATCH")
        limits[key] = value
    return limits.get(canonical, get_settings().model_quota_capacity)


async def change(action, key, capacity, token=None):
    try:
        return await asyncio.wait_for(_change(action, key, capacity, token),
                                      timeout=get_settings().model_quota_heartbeat_s)
    except ModelQuotaError:
        raise
    except Exception:
        raise ModelQuotaError("MODEL_QUOTA_STORE_UNAVAILABLE") from None


async def _change(action, key, capacity, token=None):
    for _ in range(30):
        try:
            async with db_session() as s:
                row = await s.get(ModelQuotaPool, key)
                if row is None:
                    if action != "acquire":
                        raise ModelQuotaError("MODEL_QUOTA_LEASE_LOST")
                    s.add(ModelQuotaPool(endpoint_id=key, capacity=capacity, leases={}, revision=0))
                    await s.flush()
                    continue
                if row.leases and row.capacity != capacity and action in {"acquire", "renew"}:
                    raise ModelQuotaError("MODEL_QUOTA_CONFIGURATION_MISMATCH")
                now = (await s.scalar(select(func.current_timestamp()))).replace(tzinfo=UTC).timestamp()
                leases = {key: dict(value) for key, value in row.leases.items()}
                for value in leases.values():
                    if value["expires_at"] <= now:
                        value["state"] = "quarantined"
                answer = False
                if action == "acquire" and len(leases) < capacity:
                    leases[token] = {"state": "active", "expires_at": now + get_settings().model_quota_ttl_s,
                                     "owner": f"{socket.gethostname()}:{os.getpid()}"}
                    answer = True
                elif action == "renew":
                    if token not in leases or leases[token]["state"] != "active":
                        raise ModelQuotaError("MODEL_QUOTA_LEASE_LOST")
                    leases[token]["expires_at"] = now + get_settings().model_quota_ttl_s
                    answer = True
                elif action == "release":
                    answer = leases.pop(token, None) is not None
                elif action == "quarantine" and token in leases:
                    leases[token]["state"] = "quarantined"
                    answer = True
                elif action == "inspect":
                    answer = {"endpoint_id": key, "capacity": row.capacity, "used": len(leases),
                              "quarantined": sum(v["state"] == "quarantined" for v in leases.values()),
                              "leases": [{"lease_id": token, **v} for token, v in leases.items()]}
                changed = await s.execute(update(ModelQuotaPool).where(
                    ModelQuotaPool.endpoint_id == key, ModelQuotaPool.revision == row.revision
                ).values(leases=leases, revision=row.revision+1,
                         capacity=capacity if action == "acquire" else row.capacity))
                if changed.rowcount == 1:
                    return answer
        except IntegrityError:
            pass
        await asyncio.sleep(.01)
    raise ModelQuotaError("MODEL_QUOTA_CONTENTION")


@traced("model_wait", flush=False)
async def acquire(key, capacity):
    start = time.monotonic()
    token = uuid.uuid4().hex
    try:
        async with asyncio.timeout(get_settings().model_quota_wait_s):
            while True:
                from app.cancellation import checkpoint

                await checkpoint()
                if await change("acquire", key, capacity, token):
                    return token
                await asyncio.sleep(.2)
    except (TimeoutError, asyncio.CancelledError) as exc:
        # Cancellation can race a successful commit. No HTTP operation has started:
        # removing only this UUID is safe even when the caller never saw the grant.
        try:
            await asyncio.wait_for(change("release", key, capacity, token),
                                   timeout=get_settings().model_quota_cleanup_s)
        except Exception:
            pass  # uncertain writes remain occupied and expire into quarantine
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise ModelQuotaError("MODEL_QUOTA_WAIT_TIMEOUT", wait_ms=int((time.monotonic()-start)*1000)) from None


async def inspect_pools():
    async with db_session() as s:
        rows = (await s.scalars(select(ModelQuotaPool))).all()
    pools = [await change("inspect", row.endpoint_id, row.capacity) for row in rows]
    return {"enabled": get_settings().enable_model_quota,
            "default_capacity": get_settings().model_quota_capacity,
            "wait_s": get_settings().model_quota_wait_s,
            "used": sum(p["used"] for p in pools),
            "quarantined": sum(p["quarantined"] for p in pools), "pools": pools}


async def validate_startup():
    cfg = get_settings()
    if cfg.enable_model_quota:
        if cfg.model_quota_heartbeat_s * 3 >= cfg.model_quota_ttl_s:
            raise RuntimeError("Model quota heartbeat must be below one third of lease TTL")
        for url in cfg.model_quota_limits:
            capacity_for(url)
    else:
        async with db_session() as s:
            rows = (await s.scalars(select(ModelQuotaPool))).all()
            if any(row.leases for row in rows):
                raise RuntimeError("Drain model quotas before disabling ENABLE_MODEL_QUOTA")


async def resolve_quarantine(key, token):
    """Offline only: caller must first confirm all old request clients have stopped."""
    async with db_session() as s:
        row = await s.get(ModelQuotaPool, key)
        if row is None or token not in row.leases:
            raise ModelQuotaError("MODEL_QUOTA_LEASE_NOT_FOUND")
        value = row.leases[token]
        now = (await s.scalar(select(func.current_timestamp()))).replace(tzinfo=UTC).timestamp()
        if value["state"] != "quarantined" and value["expires_at"] > now:
            raise ModelQuotaError("MODEL_QUOTA_LEASE_STILL_ACTIVE")
        changed = await s.execute(update(ModelQuotaPool).where(
            ModelQuotaPool.endpoint_id == key, ModelQuotaPool.revision == row.revision
        ).values(leases={k: v for k, v in row.leases.items() if k != token}, revision=row.revision+1))
        if changed.rowcount != 1:
            raise ModelQuotaError("MODEL_QUOTA_CONTENTION")


def client_error(client):
    """Read our own transport state through the optional B02 wrapper, not SDK text."""
    transport = getattr(client, "_transport", None)
    while transport is not None:
        if isinstance(transport, QuotaTransport):
            return transport.error
        transport = getattr(transport, "transport", None)
    return None


class TrackedStream(httpx.AsyncByteStream):
    def __init__(self, stream):
        self.stream, self.closed, self.failed = stream, False, False

    async def __aiter__(self):
        async for chunk in self.stream:
            yield chunk

    async def aclose(self):
        try:
            await self.stream.aclose()
            self.closed = True
        except BaseException:
            self.failed = True
            raise


class QuotaTransport(httpx.AsyncBaseTransport):
    def __init__(self, transport, base_url, *, request_timeout_s=120):
        self.transport = transport
        self.key, self.capacity = endpoint_id(base_url), capacity_for(base_url)
        self.request_timeout_s = min(request_timeout_s, get_settings().model_quota_request_timeout_s)
        self.error = None

    async def aclose(self):
        await self.transport.aclose()

    async def handle_async_request(self, request):
        if self.error:
            raise self.error
        try:
            return await self._request(request)
        except ModelQuotaError as exc:
            self.error = exc
            raise

    async def _request(self, request):
        cfg = get_settings()
        if cfg.model_quota_heartbeat_s * 3 >= cfg.model_quota_ttl_s:
            raise ModelQuotaError("MODEL_QUOTA_HEARTBEAT_INVALID")
        token = await acquire(self.key, self.capacity)
        response = None
        child = heartbeat = None
        closed = False
        tracked = None

        async def operation():
            nonlocal response, closed, tracked
            response = await self.transport.handle_async_request(request)
            if not response.is_closed:
                tracked = TrackedStream(response.stream)
                response.stream = tracked
            try:
                await response.aread()
                return response
            finally:
                await response.aclose()
                closed = tracked is None or (tracked.closed and not tracked.failed)

        async def renew():
            while True:
                await asyncio.sleep(cfg.model_quota_heartbeat_s)
                await change("renew", self.key, self.capacity, token)

        try:
            child = asyncio.create_task(operation())
            heartbeat = asyncio.create_task(renew())
            try:
                async with asyncio.timeout(self.request_timeout_s):
                    done, _ = await asyncio.wait([child, heartbeat], return_when=asyncio.FIRST_COMPLETED)
                    if heartbeat in done:
                        error = heartbeat.exception()
                        raise error if isinstance(error, ModelQuotaError) else ModelQuotaError("MODEL_QUOTA_LEASE_LOST")
                    result = await child
                    await change("renew", self.key, self.capacity, token)
                    return result
            except TimeoutError:
                raise ModelQuotaError("MODEL_QUOTA_REQUEST_TIMEOUT") from None
        finally:
            try:
                if child is not None and not child.done():
                    child.cancel()
                    await asyncio.wait([child], timeout=cfg.model_quota_cleanup_s)
                if child is not None and child.done():
                    await asyncio.gather(child, return_exceptions=True)
                cleanup_ok = child is None or child.done()
                if response is not None and not closed:
                    try:
                        await asyncio.wait_for(response.aclose(), timeout=cfg.model_quota_cleanup_s)
                        closed = tracked is None or (tracked.closed and not tracked.failed)
                    except (Exception, asyncio.CancelledError):
                        cleanup_ok = False
                cleanup_ok = cleanup_ok and (response is None or closed)
                if cleanup_ok:
                    if not await change("release", self.key, self.capacity, token):
                        raise ModelQuotaError("MODEL_QUOTA_LEASE_LOST")
                else:
                    await change("quarantine", self.key, self.capacity, token)
                    raise ModelQuotaError("MODEL_QUOTA_CLEANUP_UNCONFIRMED")
            finally:
                if heartbeat:
                    heartbeat.cancel()
                    await asyncio.gather(heartbeat, return_exceptions=True)
