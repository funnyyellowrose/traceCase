"""B12 bounded, best-effort execution observations; never used for admission or verdicts."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import socket
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from functools import wraps

import httpx
from sqlalchemy import func, select, update

from app.config import get_settings
from app.db import db_session
from app.models import ExecutionTrace, Run

log = logging.getLogger(__name__)
current = ContextVar("execution_trace", default=None)
parent = ContextVar("trace_parent", default=None)
attempt = ContextVar("trace_attempt", default=(None, None))
ipc_publish = ContextVar("trace_ipc_publish", default=None)


def now():
    return datetime.now(UTC)


def iso(value):
    return (value.replace(tzinfo=UTC) if value.tzinfo is None else value).isoformat() if value else None


def endpoint_id(url):
    from app.model_quota import endpoint_id as canonical

    return canonical(url)


@dataclass
class Scope:
    id: str
    run_id: int
    case_id: int
    origin: float = field(default_factory=time.monotonic)
    spans: list = field(default_factory=list)
    dropped: int = 0
    requests: int = 0
    usage_unknown: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_unknown: int = 0
    costs: dict = field(default_factory=dict)
    queue_ms: int | None = None
    closed: bool = False
    degraded: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def data(self):
        return {"schema_version": "1.0", "queue_ms": self.queue_ms,
                "spans": list(self.spans), "dropped_spans": self.dropped,
                "degraded": self.degraded, "model_requests": self.requests,
                "usage_unknown_requests": self.usage_unknown,
                "known_input_tokens": self.input_tokens, "known_output_tokens": self.output_tokens,
                "cost_unknown_requests": self.cost_unknown,
                "known_costs": {k: str(v) for k, v in self.costs.items()}}


async def persist(scope, state=None):
    publish = ipc_publish.get()
    if publish is not None:
        publish(scope.data())
        return
    if scope.closed and state is None:
        return
    async def write():
        async with scope.lock:
            async with db_session(fenced=False) as s:
                values = {"data": scope.data()}
                if state is not None:
                    values.update(state=state, finished_at=now())
                await s.execute(update(ExecutionTrace).where(ExecutionTrace.id == scope.id,
                    ExecutionTrace.state == "running").values(**values))
    try:
        await asyncio.wait_for(write(), get_settings().telemetry_write_timeout_s)
    except Exception:
        scope.degraded = True
        log.warning("Execution observation write unavailable", extra={"trace_id": scope.id})


async def observe(run_id, case_id, operation):
    if not get_settings().enable_execution_metrics:
        return await operation()
    scope = Scope(uuid.uuid4().hex, run_id, case_id)
    async def start():
        async with db_session(fenced=False) as s:
            run = await s.get(Run, run_id)
            if run is None:
                return False
            created = run.created_at.replace(tzinfo=UTC) if run.created_at.tzinfo is None else run.created_at
            scope.queue_ms = max(0, int((now()-created).total_seconds()*1000))
            s.add(ExecutionTrace(id=scope.id, run_id=run_id, case_id=case_id,
                worker_id=f"{socket.gethostname()}:{os.getpid()}", data=scope.data()))
        return True
    try:
        started = await asyncio.wait_for(start(), get_settings().telemetry_write_timeout_s)
    except Exception:
        log.warning("Execution observation start unavailable")
        started = False
    if not started:
        return await operation()
    token, parent_token = current.set(scope), parent.set(None)
    log.info(json.dumps({"event": "execution_trace_started", "trace_id": scope.id,
                         "run_id": run_id, "case_id": case_id}))
    state = "interrupted"
    try:
        result = await operation()
        state = result if isinstance(result, str) and result in {"passed", "failed", "error", "ignored"} else "completed"
        return result
    except asyncio.CancelledError:
        state = "cancelled"
        raise
    finally:
        scope.closed = True
        try:
            await persist(scope, state)
        finally:
            log.info(json.dumps({"event": "execution_trace_finished", "trace_id": scope.id,
                "run_id": run_id, "case_id": case_id, "state": state}))
            current.reset(token)
            parent.reset(parent_token)


@contextmanager
def attempt_context(number, identity):
    token = attempt.set((number, identity))
    try:
        yield
    finally:
        attempt.reset(token)


@asynccontextmanager
async def span(name, *, flush=True, **attributes):
    scope = current.get()
    if scope is None or scope.closed:
        yield None
        return
    identity = uuid.uuid4().hex
    number, aid = attempt.get()
    event = {"id": identity, "parent_id": parent.get(), "name": name,
             "attempt_number": number, "attempt_id": aid,
             "offset_ms": round((time.monotonic()-scope.origin)*1000, 3), "state": "running",
             "duration_ms": None, **attributes}
    if len(scope.spans) < get_settings().telemetry_max_spans:
        scope.spans.append(event)
    else:
        scope.dropped += 1
    token = parent.set(identity)
    start = time.monotonic()
    try:
        await persist(scope)
        start = time.monotonic()
        event["offset_ms"] = round((start-scope.origin)*1000, 3)
        yield event
        if event["state"] == "running":
            event["state"] = "ok"
    except BaseException as exc:
        event["state"] = "cancelled" if isinstance(exc, asyncio.CancelledError) else "error"
        # Exception messages, prompts, URLs and response bodies may contain secrets.
        event["error_type"] = type(exc).__name__[:80]
        raise
    finally:
        parent.reset(token)
        event["duration_ms"] = round((time.monotonic()-start)*1000, 3)
        if not scope.closed and flush:
            await persist(scope)


def traced(name, *, flush=True):
    def decorate(fn):
        @wraps(fn)
        async def wrapped(*args, **kwargs):
            async with span(name, flush=flush):
                return await fn(*args, **kwargs)
        return wrapped
    return decorate


def integer(value):
    return value if type(value) is int and 0 <= value <= 10**12 else None


def usage_from(data):
    usage = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        return None
    inputs, outputs = integer(usage.get("prompt_tokens")), integer(usage.get("completion_tokens"))
    return (inputs, outputs) if inputs is not None and outputs is not None else None


def price_for(endpoint, model, inputs, outputs):
    price = get_settings().telemetry_model_prices.get(f"{endpoint}:{model}")
    if not isinstance(price, dict):
        return None
    try:
        a, b = Decimal(str(price["input_per_million"])), Decimal(str(price["output_per_million"]))
        currency = price["currency"]
        if not a.is_finite() or not b.is_finite() or a < 0 or b < 0:
            return None
        if currency not in {"USD", "CNY", "EUR"}:
            return None
        return {"currency": currency, "amount": str((a*inputs+b*outputs)/1_000_000),
                "input_per_million": str(a), "output_per_million": str(b)}
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return None


class MetricsTransport(httpx.AsyncBaseTransport):
    """Innermost transport: one observation per physical HTTP call, before SDK retries."""
    def __init__(self, transport, base_url, phase):
        self.transport, self.endpoint, self.phase = transport, endpoint_id(base_url), phase

    async def aclose(self):
        await self.transport.aclose()

    async def handle_async_request(self, request):
        scope = current.get()
        if scope is None or scope.closed:
            return await self.transport.handle_async_request(request)
        scope.requests += 1
        scope.usage_unknown += 1
        scope.cost_unknown += 1
        async with span("model_http", phase=self.phase, endpoint_id=self.endpoint) as event:
            # Only accept an exact configured model name; do not store arbitrary request text.
            model = None
            try:
                body = json.loads(request.content)
                raw = body.get("model")
                if isinstance(raw, str) and len(raw) <= 120:
                    model = raw
                    event["model_id"] = hashlib.sha256(raw.encode()).hexdigest()[:16]
            except (ValueError, TypeError, AttributeError, httpx.RequestNotRead):
                pass
            response = await self.transport.handle_async_request(request)
            event["http_status"] = response.status_code
            request_id = response.headers.get("x-request-id") or response.headers.get("request-id")
            if request_id:
                event["provider_request_id_hash"] = hashlib.sha256(request_id.encode()).hexdigest()[:24]
            try:
                await response.aread()
                data = None
                if len(response.content) <= 8*1024*1024:
                    try:
                        data = response.json()
                    except ValueError:
                        pass
                usage = usage_from(data) if response.is_success else None
                if usage:
                    inputs, outputs = usage
                    scope.usage_unknown -= 1
                    scope.input_tokens += inputs
                    scope.output_tokens += outputs
                    event.update(input_tokens=inputs, output_tokens=outputs)
                    cost = price_for(self.endpoint, model, inputs, outputs)
                    if cost is not None:
                        scope.cost_unknown -= 1
                        event["estimated_cost"] = cost
                        currency = cost["currency"]
                        scope.costs[currency] = scope.costs.get(currency, Decimal(0))+Decimal(cost["amount"])
                if not response.is_success:
                    event["state"] = "http_error"
                return response
            finally:
                await response.aclose()


async def run_status(s, run):
    rows = list(await s.scalars(select(ExecutionTrace).where(ExecutionTrace.run_id == run.id)
        .order_by(ExecutionTrace.started_at.desc(), ExecutionTrace.id).limit(101)))
    truncated = len(rows) > 100
    rows = rows[:100]
    from app.models import CancellationRequest, RecoveryExecution, RecoveryPolicy

    cancellation = await s.get(CancellationRequest, run.id)
    policy = await s.get(RecoveryPolicy, run.id)
    cancel_ms = None
    if cancellation and cancellation.finished_at:
        cancel_ms = max(0, int((cancellation.finished_at-cancellation.requested_at).total_seconds()*1000))
    recovery_ms = None
    if policy and policy.source_execution:
        source = await s.get(RecoveryExecution, policy.source_execution)
        original = await s.get(Run, source.run_id) if source else None
        if original and original.finished_at and run.started_at:
            recovery_ms = max(0, int((run.started_at-original.finished_at).total_seconds()*1000))
    return {"schema_version": "1.0", "enabled": get_settings().enable_execution_metrics,
            "run_id": run.id, "coverage": "observed" if rows else "unknown", "truncated": truncated,
            "cancel_latency_ms": cancel_ms, "recovery_gap_ms": recovery_ms,
            "traces": [{"id": x.id, "case_id": x.case_id, "worker_id": x.worker_id,
                "state": x.state, "started_at": iso(x.started_at), "finished_at": iso(x.finished_at),
                "duration_ms": max(0, int((x.finished_at-x.started_at).total_seconds()*1000)) if x.finished_at else None,
                "observation_incomplete": x.state == "running" and run.status not in {"pending", "running"},
                **x.data} for x in rows]}


async def overview(s):
    from app.models import (AccountLeasePool, BrowserPool, CancellationCase, DeliveryCase,
                            ModelQuotaPool, RecoveryExecution, RunResult, ScheduledCase)

    cfg = get_settings()
    async def states(model):
        return dict((await s.execute(select(model.state, func.count()).group_by(model.state))).all())
    pools = {}
    for name, model, enabled in (("browser", BrowserPool, cfg.enable_browser_quota),
                                ("account", AccountLeasePool, cfg.enable_account_leases),
                                ("model", ModelQuotaPool, cfg.enable_model_quota)):
        rows = list(await s.scalars(select(model)))
        leases = [lease for row in rows for lease in (row.leases or {}).values()]
        pools[name] = {"enabled": enabled, "used": len(leases) if enabled else None,
            "quarantined": sum(x.get("state") == "quarantined" for x in leases) if enabled else None}
    rows = list(await s.scalars(select(ExecutionTrace).order_by(ExecutionTrace.started_at.desc()).limit(1000)))
    phase_stats = {}
    for row in rows:
        for event in row.data.get("spans", []):
            if event.get("duration_ms") is not None:
                phase_stats.setdefault(event["name"], []).append(event["duration_ms"])
    failures = list(await s.scalars(select(RunResult).where(RunResult.status.in_(("error", "failed")))
                                   .order_by(RunResult.id.desc()).limit(1000)))
    categories = {key: 0 for key in ("business", "model", "browser", "judge", "execution", "unknown")}
    for result in failures:
        category = (result.diagnosis or {}).get("category", "unknown")
        categories[category if category in categories else "unknown"] += 1
    heartbeats = list(await s.scalars(select(RecoveryExecution.heartbeat_at).where(RecoveryExecution.state == "active")))
    heartbeat_age = max((max(0, (now()-(h.replace(tzinfo=UTC) if h.tzinfo is None else h)).total_seconds())
                         for h in heartbeats), default=None) if cfg.enable_worker_recovery else None
    return {"enabled": cfg.enable_execution_metrics, "sample_limit": 1000,
        "sample_count": len(rows), "model_requests": sum(x.data.get("model_requests", 0) for x in rows),
        "usage_unknown_requests": sum(x.data.get("usage_unknown_requests", 0) for x in rows),
        "known_input_tokens": sum(x.data.get("known_input_tokens", 0) for x in rows),
        "known_output_tokens": sum(x.data.get("known_output_tokens", 0) for x in rows),
        "cost_unknown_requests": sum(x.data.get("cost_unknown_requests", 0) for x in rows),
        "degraded_traces": sum(bool(x.data.get("degraded")) for x in rows),
        "open_observations": sum(x.state == "running" for x in rows),
        "phase_stats": {key: {"count": len(values), "total_ms": round(sum(values), 3),
            "p95_ms": sorted(values)[math.ceil(len(values)*.95)-1]} for key, values in phase_stats.items()},
        "error_sample_count": len(failures), "error_categories": categories,
        "worker_heartbeat_age_max_s": heartbeat_age,
        "sources": {"scheduler": cfg.enable_fair_scheduler, "delivery": cfg.enable_reliable_submission,
                    "recovery": cfg.enable_worker_recovery, "cancellation": cfg.enable_cancel_propagation},
        "pools": pools, "scheduler": await states(ScheduledCase), "delivery": await states(DeliveryCase),
        "recovery": await states(RecoveryExecution), "cancellation": await states(CancellationCase)}


def prometheus(data):
    lines = []
    def gauge(name, value, labels=""):
        lines.extend([f"# TYPE tracecase_{name} gauge", f"tracecase_{name}{labels} {value}"])
    gauge("execution_metrics_enabled", int(data["enabled"]))
    for key in ("sample_count", "model_requests", "usage_unknown_requests", "known_input_tokens",
                "known_output_tokens", "cost_unknown_requests", "degraded_traces", "open_observations"):
        gauge("window_"+key, data[key])
    for name, values in data["pools"].items():
        for key in ("used", "quarantined"):
            if values[key] is not None:
                gauge(f"{name}_{key}", values[key])
    for name in ("scheduler", "delivery", "recovery", "cancellation"):
        if not data["sources"][name]:
            continue
        # Fixed label vocabulary; never use run, user, endpoint, prompt or exception labels.
        for state in ("queued", "pending", "publishing", "published", "active", "running",
                      "stopping", "review", "quarantined", "completed", "cancelled", "resolved", "error"):
            gauge(f"{name}_{state}", data[name].get(state, 0))
    if data["worker_heartbeat_age_max_s"] is not None:
        gauge("worker_heartbeat_age_max_seconds", data["worker_heartbeat_age_max_s"])
    for category, count in data["error_categories"].items():
        gauge(f"window_error_{category}", count)
    for name in ("attempt", "browser_agent", "judge", "model_http", "browser_wait", "account_wait",
                 "model_wait", "run_slot_wait", "legacy_lease_wait", "session_capture", "session_restore", "artifact_upload"):
        if name in data["phase_stats"]:
            gauge(f"window_{name}_p95_ms", data["phase_stats"][name]["p95_ms"])
    return "\n".join(lines)+"\n"
