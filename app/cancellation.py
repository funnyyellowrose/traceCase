"""B11 persistent cancellation, independent supervision and verified local cleanup."""
from __future__ import annotations

import asyncio
import logging
import os
import socket
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx
from fastapi import HTTPException
from sqlalchemy import event, func, select, update
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import db_session
from app.models import (CancellationCase, CancellationRequest, DeliveryCase, RecoveryExecution,
                        Run, RunAttempt, RunResult, ScheduledCase, TestCase)

log = logging.getLogger(__name__)
LIVE = ("active", "stopping", "quarantined")
PROTECTED = {"run", "run_result", "run_attempt", "credential"}


@dataclass
class Scope:
    identity: str
    run_id: int
    stopping: bool = False
    browsers: list = field(default_factory=list)
    clients: list = field(default_factory=list)
    requests: set = field(default_factory=set)
    uncertain: bool = False


current = ContextVar("cancellation_scope", default=None)


@event.listens_for(Session, "before_flush")
def record_orm_writes(session, *_):
    if current.get() and any(getattr(x, "__tablename__", None) in PROTECTED
                             for x in [*session.new, *session.dirty, *session.deleted]):
        session.info["cancel_business_write"] = True


@event.listens_for(Session, "do_orm_execute")
def record_sql_writes(execute):
    if current.get() and (execute.is_update or execute.is_delete or execute.is_insert):
        if getattr(getattr(execute.statement, "table", None), "name", None) in PROTECTED:
            execute.session.info["cancel_business_write"] = True


def tracked_browsers():
    scope = current.get()
    return scope.browsers if scope else None


def ensure_open():
    scope = current.get()
    if scope and scope.stopping:
        raise asyncio.CancelledError("RUN_CANCELLED")


async def checkpoint():
    scope = current.get()
    if scope is None:
        return
    ensure_open()
    async with db_session(fenced=False) as s:
        row = await s.get(CancellationCase, scope.identity)
        run = await s.get(Run, scope.run_id)
        if not row or row.state != "active" or not run or run.status not in {"pending", "running"}:
            scope.stopping = True
            raise asyncio.CancelledError("RUN_CANCELLED")


async def fence(s):
    scope = current.get()
    if scope is None:
        return
    await s.flush()
    if not s.info.get("cancel_business_write"):
        return
    # Run lock first, like the cancel API: whichever transaction wins is ordered
    # before the other. Resource-pool cleanup writes deliberately remain allowed.
    changed = await s.execute(update(Run).where(Run.id == scope.run_id,
        Run.status.in_(("pending", "running"))).values(status=Run.status))
    owner = await s.execute(update(CancellationCase).where(CancellationCase.id == scope.identity,
        CancellationCase.state == "active", CancellationCase.expires_at > func.current_timestamp())
        .values(state=CancellationCase.state))
    if changed.rowcount != 1 or owner.rowcount != 1 or scope.stopping:
        raise asyncio.CancelledError("RUN_CANCELLED")


async def claim(run_id, case_id):
    async with db_session(fenced=False) as s:
        if await s.scalar(select(CancellationCase.id).where(CancellationCase.run_id == run_id,
                                                           CancellationCase.case_id == case_id)):
            return False
        if not get_settings().enable_cancel_propagation:
            return None
        locked = await s.execute(update(Run).where(Run.id == run_id,
            Run.status.in_(("pending", "running"))).values(status=Run.status))
        if not locked.rowcount:
            return False
        # Another worker could have inserted while this transaction waited for Run.
        if await s.scalar(select(CancellationCase.id).where(CancellationCase.run_id == run_id,
                                                           CancellationCase.case_id == case_id)):
            return False
        run = await s.get(Run, run_id)
        if case_id not in (run.case_ids or []):
            return False
        identity = uuid.uuid4().hex
        now = await s.scalar(select(func.current_timestamp()))
        s.add(CancellationCase(id=identity, run_id=run_id, case_id=case_id,
            owner=f"{socket.gethostname()}:{os.getpid()}",
            expires_at=now+timedelta(seconds=get_settings().cancel_owner_ttl_s)))
    return identity


async def cancel_result(s, run_id, case_id, reason):
    from app.diagnosis import build_diagnosis

    if not await s.get(Run, run_id) or not await s.get(TestCase, case_id):
        return
    result = await s.scalar(select(RunResult).where(RunResult.run_id == run_id,
                                                  RunResult.case_id == case_id))
    if result is None:
        result = RunResult(run_id=run_id, case_id=case_id, status="error", error=reason, attempts=0)
        s.add(result)
    elif result.status == "running":
        result.status, result.error = "error", reason
    await s.flush()
    if result.error == reason:
        result.diagnosis = build_diagnosis(result, code="RUN_CANCELLED" if reason == "cancelled" else reason)
    await s.execute(update(RunAttempt).where(RunAttempt.result_id == result.id,
        RunAttempt.status == "running").values(status="cancelled", error=reason, finished_at=datetime.now(UTC)))


async def request(s, run, actor):
    """Caller holds the transaction; serialize request, claims and result commits."""
    locked = await s.execute(update(Run).where(Run.id == run.id,
        Run.status.in_(("pending", "running", "cancelled"))).values(status="cancelled"))
    if not locked.rowcount:
        return
    await s.refresh(run)
    if await s.get(CancellationRequest, run.id):
        return
    s.add(CancellationRequest(run_id=run.id, actor=actor))
    now = await s.scalar(select(func.current_timestamp()))
    rows = {x.case_id: x for x in await s.scalars(select(CancellationCase).where(CancellationCase.run_id == run.id))}
    for cid in dict.fromkeys(run.case_ids or []):
        if cid in rows:
            if rows[cid].state == "active":
                rows[cid].state = "stopping"
            continue
        # A pre-upgrade/untracked execution is not proof of cleanup. Fail closed.
        active = await s.scalar(select(RunResult.id).where(RunResult.run_id == run.id,
            RunResult.case_id == cid, RunResult.status == "running"))
        row = CancellationCase(id=uuid.uuid4().hex, run_id=run.id, case_id=cid,
            state="quarantined" if active else "cancelled", owner="unclaimed", expires_at=now,
            reason="CANCEL_UNTRACKED_EXECUTION" if active else "cancelled")
        s.add(row)
        if not active:
            await cancel_result(s, run.id, cid, "cancelled")
    await s.execute(update(ScheduledCase).where(ScheduledCase.run_id == run.id,
        ScheduledCase.state == "queued").values(state="cancelled", reason="cancelled"))
    await s.execute(update(DeliveryCase).where(DeliveryCase.run_id == run.id,
        DeliveryCase.state.in_(("pending", "publishing", "published"))).values(state="cancelled", error="cancelled"))
    await s.flush()


async def bounded(awaitable, seconds):
    task = asyncio.ensure_future(awaitable)
    done, _ = await asyncio.wait((task,), timeout=max(.01, seconds))
    if task not in done:
        task.cancel()
        task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        return False
    if task.cancelled():
        return False
    try:
        task.result()
        return True
    except Exception:
        return False


async def cleanup(scope, child):
    from app.browser_quota import confirm_processes_stopped, remember_process

    deadline = time.monotonic()+get_settings().cancel_cleanup_s
    if not child.done():
        child.cancel()
        await asyncio.wait((child,), timeout=max(.01, (deadline-time.monotonic())/2))
    ok = child.done()
    for task in list(scope.requests):
        if not task.done():
            task.cancel()
    for client in scope.clients:
        ok = await bounded(client.aclose(), deadline-time.monotonic()) and ok
    for item in scope.browsers:
        try:
            remember_process(item["browser"])
            stopped = await bounded(item["browser"].kill(), (deadline-time.monotonic())/2)
            confirmed = await bounded(confirm_processes_stopped(item["processes"]), deadline-time.monotonic())
            ok = stopped and confirmed and ok
        except Exception:
            ok = False
    return ok and not scope.uncertain and all(t.done() for t in scope.requests)


async def finish(identity, *, confirmed, cancelled):
    async with db_session(fenced=False) as s:
        row = await s.get(CancellationCase, identity)
        if row is None or row.state not in {"active", "stopping"}:
            return
        row.state = ("cancelled" if cancelled else "completed") if confirmed else "quarantined"
        row.reason = ("cancelled" if cancelled else None) if confirmed else "CANCEL_CLEANUP_UNCONFIRMED"
        if cancelled:
            await cancel_result(s, row.run_id, row.case_id,
                                "cancelled" if confirmed else "CANCEL_CLEANUP_UNCONFIRMED")
        if cancelled and confirmed:
            await s.execute(update(DeliveryCase).where(DeliveryCase.run_id == row.run_id,
                DeliveryCase.case_id == row.case_id, DeliveryCase.state.in_(("running", "quarantined")))
                .values(state="cancelled", error="cancelled"))
            await s.execute(update(ScheduledCase).where(ScheduledCase.run_id == row.run_id,
                ScheduledCase.case_id == row.case_id, ScheduledCase.state.in_(("running", "quarantined")))
                .values(state="cancelled", reason="cancelled"))


async def supervised(run_id, case_id, operation):
    identity = await claim(run_id, case_id)
    if identity is False:
        return "ignored"
    if identity is None:
        return await operation()
    scope = Scope(identity, run_id)
    token = current.set(scope)
    child = asyncio.create_task(operation())
    cancelled = False

    async def observe():
        while True:
            await asyncio.sleep(get_settings().cancel_poll_s)
            async with db_session(fenced=False) as s:
                run = await s.get(Run, run_id)
                row = await s.get(CancellationCase, identity)
                if not row or row.state == "quarantined":
                    scope.stopping = True
                    return
                if not run or run.status == "cancelled":
                    scope.stopping = True
                    return
                now = await s.scalar(select(func.current_timestamp()))
                await s.execute(update(CancellationCase).where(CancellationCase.id == identity,
                    CancellationCase.state == "active").values(
                        expires_at=now+timedelta(seconds=get_settings().cancel_owner_ttl_s)))
    observer = asyncio.create_task(observe())
    failure = None
    result = "error"
    try:
        done, _ = await asyncio.wait((child, observer), return_when=asyncio.FIRST_COMPLETED)
        if observer in done:
            observer.result()
            cancelled = True
        else:
            result = await child
    except BaseException as exc:
        failure = exc
    finally:
        # A callback may have observed cancellation before the poller woke up.
        try:
            try:
                async with db_session(fenced=False) as s:
                    run = await s.get(Run, run_id)
                    cancelled = cancelled or bool(run and run.status == "cancelled")
            finally:
                scope.stopping = True
                confirmed = await cleanup(scope, child)
            await finish(identity, confirmed=confirmed, cancelled=cancelled)
        finally:
            scope.stopping = True
            observer.cancel()
            await asyncio.gather(observer, return_exceptions=True)
            if child.done():
                await asyncio.gather(child, return_exceptions=True)
            else:
                child.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
            current.reset(token)
    if cancelled:
        return "error"
    if failure:
        raise failure
    return result


async def resolve(identity, decision, actor):
    from app.attempts import redact

    if not get_settings().enable_cancel_propagation:
        raise HTTPException(409, "Cancellation propagation is disabled")
    if not decision.confirm_processes_stopped or not decision.confirm_effects_reviewed or not decision.note.strip():
        raise HTTPException(400, "Confirm stopped processes, reviewed effects and provide a note")
    async with db_session(fenced=False) as s:
        changed = await s.execute(update(CancellationCase).where(CancellationCase.id == identity,
            CancellationCase.state == "quarantined").values(state="cancelled", reason="cancelled",
                resolution={"actor": actor, "note": redact(decision.note),
                            "at": str(await s.scalar(select(func.current_timestamp())))}))
        if not changed.rowcount:
            raise HTTPException(409, "Cancellation ownership is stale or already resolved")
        row = await s.get(CancellationCase, identity)
        await cancel_result(s, row.run_id, row.case_id, "cancelled")
        await s.execute(update(DeliveryCase).where(DeliveryCase.run_id == row.run_id,
            DeliveryCase.case_id == row.case_id, DeliveryCase.state.in_(("running", "quarantined")))
            .values(state="cancelled", error="cancelled"))
        await s.execute(update(ScheduledCase).where(ScheduledCase.run_id == row.run_id,
            ScheduledCase.case_id == row.case_id, ScheduledCase.state.in_(("running", "quarantined")))
            .values(state="cancelled", reason="cancelled"))
        await s.execute(update(RecoveryExecution).where(RecoveryExecution.run_id == row.run_id,
            RecoveryExecution.case_id == row.case_id, RecoveryExecution.state.in_(("active", "review")))
            .values(state="resolved", resolution={"action": "close", "actor": actor,
                "note": redact(decision.note), "source": f"cancellation:{identity}"}))
        rid = row.run_id
    from app.engine import finalize_run

    await finalize_run(rid)
    return {"id": identity, "state": "cancelled"}


class CancelTransport(httpx.AsyncBaseTransport):
    """Check every physical request, including SDK retries; track local body closure."""
    def __init__(self, transport):
        self.transport = transport

    async def aclose(self):
        await self.transport.aclose()

    async def handle_async_request(self, request):
        await checkpoint()
        scope = current.get()
        task = asyncio.current_task()
        if scope:
            scope.requests.add(task)
        try:
            response = await self.transport.handle_async_request(request)
            try:
                await response.aread()
                return response
            finally:
                try:
                    await response.aclose()
                except BaseException:
                    if scope:
                        scope.uncertain = True
                    raise
        finally:
            if scope:
                scope.requests.discard(task)


async def status(s, run_id=None):
    query = select(CancellationCase).order_by(CancellationCase.run_id.desc(), CancellationCase.case_id)
    query = query.where(CancellationCase.run_id == run_id) if run_id is not None else query.where(
        CancellationCase.state.in_(("stopping", "quarantined")))
    rows = (await s.scalars(query.limit(100))).all()
    req = await s.get(CancellationRequest, run_id) if run_id is not None else None
    return {"enabled": get_settings().enable_cancel_propagation, "state": req.state if req else None,
        "requested_at": str(req.requested_at) if req else None,
        "finished_at": str(req.finished_at) if req and req.finished_at else None,
        "poll_s": get_settings().cancel_poll_s, "cleanup_s": get_settings().cancel_cleanup_s,
        "cases": [{"id": x.id, "run_id": x.run_id, "case_id": x.case_id,
            "state": x.state, "reason": x.reason, "resolution": x.resolution} for x in rows]}


async def tick():
    from app.engine import finalize_run

    async with db_session(fenced=False) as s:
        await s.execute(update(CancellationCase).where(CancellationCase.state.in_(("active", "stopping")),
            CancellationCase.expires_at <= func.current_timestamp()).values(
                state="quarantined", reason="CANCEL_OWNER_UNREACHABLE"))
        requests = (await s.scalars(select(CancellationRequest).where(CancellationRequest.state != "completed"))).all()
        ids = []
        for req in requests:
            states = list(await s.scalars(select(CancellationCase.state).where(CancellationCase.run_id == req.run_id)))
            req.state = "quarantined" if "quarantined" in states else "requested"
            from app.outbox import LIVE as DELIVERY_LIVE

            recovery_pending = await s.scalar(select(RecoveryExecution.id).where(
                RecoveryExecution.run_id == req.run_id,
                RecoveryExecution.state.in_(("active", "review"))).limit(1))
            delivery_pending = await s.scalar(select(DeliveryCase.id).where(
                DeliveryCase.run_id == req.run_id, DeliveryCase.state.in_(DELIVERY_LIVE)).limit(1))
            if not any(x in LIVE for x in states) and not recovery_pending and not delivery_pending:
                req.state, req.finished_at = "completed", datetime.now(UTC)
            ids.append(req.run_id)
    for rid in ids:
        await finalize_run(rid)


class Monitor:
    def __init__(self):
        self.task = None

    async def start(self):
        cfg = get_settings()
        async with db_session(fenced=False) as s:
            live = await s.scalar(select(CancellationCase.id).where(CancellationCase.state.in_(LIVE)).limit(1))
            if live and not cfg.enable_cancel_propagation:
                raise RuntimeError("Drain B11 cancellation owners before disabling cancellation propagation")
        if cfg.enable_cancel_propagation:
            from app.outbox import initialize

            await initialize()
            if cfg.cancel_owner_ttl_s < cfg.cancel_cleanup_s+3*cfg.cancel_poll_s:
                raise RuntimeError("B11 owner TTL must cover cleanup plus three polling intervals")
            self.task = asyncio.create_task(self.loop())

    async def loop(self):
        while True:
            try:
                await tick()
            except Exception:
                log.exception("Cancellation scan failed; pending cleanup retained")
            await asyncio.sleep(get_settings().cancel_poll_s)

    async def stop(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
