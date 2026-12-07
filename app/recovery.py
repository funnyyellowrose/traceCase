"""B10 fail-closed execution ownership, heartbeat and reviewed bounded recovery."""
from __future__ import annotations

import asyncio
import logging
import os
import socket
import uuid
from contextvars import ContextVar
from datetime import timedelta

from fastapi import HTTPException
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from app.config import get_settings
from app.db import db_session
from app.models import (DeliveryCase, RecoveryExecution, RecoveryPolicy, Run, RunResult,
                        ScheduledCase, TestCase)

log = logging.getLogger(__name__)
ownership = ContextVar("recovery_execution", default=None)


class OwnershipLost(Exception):
    pass


async def fence(session, *, write):
    identity = ownership.get()
    if identity is None:
        return
    valid = (RecoveryExecution.id == identity, RecoveryExecution.state == "active",
             RecoveryExecution.expires_at > func.current_timestamp())
    if write:
        # This no-op UPDATE takes the same row lock as expiry/review. The guard and
        # all result/attempt/credential writes commit or roll back together.
        changed = await session.execute(update(RecoveryExecution).where(*valid)
                                        .values(heartbeat_at=RecoveryExecution.heartbeat_at))
        alive = changed.rowcount == 1
    else:
        alive = await session.scalar(select(RecoveryExecution.id).where(*valid))
    if not alive:
        raise OwnershipLost("WORKER_OWNERSHIP_LOST")


async def policy(s, run_id, safety="review", *, source=None, depth=0):
    if get_settings().enable_worker_recovery:
        run = await s.get(Run, run_id)
        hashes = {}
        for cid in run.case_ids:
            case = await s.get(TestCase, cid)
            if case:
                hashes[str(cid)] = await fingerprint(s, run, case)
        s.add(RecoveryPolicy(run_id=run_id, safety=safety, source_execution=source, depth=depth,
                             case_hashes=hashes))


async def fingerprint(s, run, case):
    from app.models import Environment, Project
    from app.outbox import digest

    project = await s.get(Project, run.project_id)
    env = await s.get(Environment, run.environment_id) if run.environment_id else None
    return digest({"created_at": str(case.created_at), "case": {key: getattr(case, key) for key in
        ("prompt", "expected", "preconditions", "test_data", "steps", "start_url", "role", "assertions")},
        "target": env.base_url if env and env.base_url else project.base_url if project else None})


async def claim(run_id, case_id):
    async with db_session(fenced=False) as s:
        existing = await s.scalar(select(RecoveryExecution.id).where(
            RecoveryExecution.run_id == run_id, RecoveryExecution.case_id == case_id))
        if existing:
            return False
        if not get_settings().enable_worker_recovery:
            return None
        run, case = await s.get(Run, run_id), await s.get(TestCase, case_id)
        if not run or case_id not in (run.case_ids or []) or run.status not in {"pending", "running"}:
            return False
        declaration = await s.get(RecoveryPolicy, run_id)
        snapshot = await fingerprint(s, run, case) if case else "missing"
        changed_input = case is None or (declaration is not None and declaration.case_hashes.get(str(case_id)) != snapshot)
        safety = declaration.safety if declaration and not changed_input else "review"
        now = await s.scalar(select(func.current_timestamp()))
        identity = uuid.uuid4().hex
        row = RecoveryExecution(id=identity, run_id=run_id, case_id=case_id,
            case_created_at=case.created_at if case else now, fingerprint=snapshot, safety=safety,
            owner=f"{socket.gethostname()}:{os.getpid()}", heartbeat_at=now,
            expires_at=now+timedelta(seconds=get_settings().recovery_ttl_s))
        s.add(row)
        try:
            await s.flush()
        except IntegrityError:
            await s.rollback()
            return False
    if changed_input:
        await review(identity, "WORKER_INPUT_CHANGED")
        return False
    return identity


async def validate_inputs(s, run, case):
    identity = ownership.get()
    if identity:
        row = await s.get(RecoveryExecution, identity)
        if not row or await fingerprint(s, run, case) != row.fingerprint:
            raise OwnershipLost("WORKER_INPUT_CHANGED")


async def renew(identity):
    async with db_session(fenced=False) as s:
        now = await s.scalar(select(func.current_timestamp()))
        changed = await s.execute(update(RecoveryExecution).where(RecoveryExecution.id == identity,
            RecoveryExecution.state == "active", RecoveryExecution.expires_at > now)
            .values(heartbeat_at=now, expires_at=now+timedelta(seconds=get_settings().recovery_ttl_s)))
        return changed.rowcount == 1


async def review(identity, reason, *, expired_only=False):
    from app.attempts import interrupt_attempts
    from app.scheduler import terminal_result

    async with db_session(fenced=False) as s:
        query = update(RecoveryExecution).where(RecoveryExecution.id == identity,
            RecoveryExecution.state == "active")
        if expired_only:
            query = query.where(RecoveryExecution.expires_at <= func.current_timestamp())
        changed = await s.execute(query.values(state="review", reason=reason))
        if not changed.rowcount:
            return
        row = await s.get(RecoveryExecution, identity)
        await terminal_result(s, row, reason)
        await interrupt_attempts(s, select(RunResult.id).where(RunResult.run_id == row.run_id,
            RunResult.case_id == row.case_id), reason)
        await s.execute(update(DeliveryCase).where(DeliveryCase.run_id == row.run_id,
            DeliveryCase.case_id == row.case_id, DeliveryCase.state.in_(("running", "pending", "publishing", "published")))
            .values(state="quarantined", error=reason))
        await s.execute(update(ScheduledCase).where(ScheduledCase.run_id == row.run_id,
            ScheduledCase.case_id == row.case_id, ScheduledCase.state.in_(("running", "queued")))
            .values(state="quarantined", reason=reason))


async def supervised(run_id, case_id, operation):
    identity = await claim(run_id, case_id)
    if identity is False:
        return "ignored"
    if identity is None:
        return await operation()
    context = ownership.set(identity)
    task = asyncio.create_task(operation())
    async def heartbeat():
        while True:
            await asyncio.sleep(get_settings().recovery_heartbeat_s)
            if not await renew(identity):
                raise OwnershipLost("WORKER_OWNERSHIP_LOST")
    pulse = asyncio.create_task(heartbeat())
    try:
        done, _ = await asyncio.wait((task, pulse), return_when=asyncio.FIRST_COMPLETED)
        if pulse in done:
            pulse.result()
        result = await task
        async with db_session(fenced=False) as s:
            row = await s.scalar(select(RunResult).where(RunResult.run_id == run_id,
                RunResult.case_id == case_id).order_by(RunResult.id.desc()).limit(1))
            unsafe = row and row.error in {"browser_cleanup_unconfirmed", "ACCOUNT_CLEANUP_UNCONFIRMED",
                                           "MODEL_QUOTA_CLEANUP_UNCONFIRMED"}
        if unsafe:
            await review(identity, "WORKER_CLEANUP_UNCONFIRMED")
        else:
            async with db_session(fenced=False) as s:
                await fence(s, write=True)
                from app.scheduler import terminal_result

                execution = await s.get(RecoveryExecution, identity)
                await terminal_result(s, execution, "WORKER_EXECUTION_NO_RESULT")
                await s.execute(update(RecoveryExecution).where(RecoveryExecution.id == identity,
                    RecoveryExecution.state == "active").values(state="completed"))
        return result
    except BaseException:
        await review(identity, "WORKER_EXECUTION_INTERRUPTED")
        raise
    finally:
        pulse.cancel()
        task.cancel()
        await asyncio.gather(pulse, return_exceptions=True)
        # Losing ownership must not wait forever for a hung SDK cancellation.
        done, _ = await asyncio.wait((task,), timeout=get_settings().recovery_cleanup_s)
        if task in done:
            await asyncio.gather(task, return_exceptions=True)
        else:
            task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        ownership.reset(context)


async def scan():
    async with db_session(fenced=False) as s:
        ids = (await s.scalars(select(RecoveryExecution.id).where(RecoveryExecution.state == "active",
            RecoveryExecution.expires_at <= func.current_timestamp()))).all()
    for identity in ids:
        await review(identity, "WORKER_HEARTBEAT_EXPIRED", expired_only=True)


async def decide(identity, decision, actor):
    if not get_settings().enable_worker_recovery:
        raise HTTPException(409, "Worker recovery is disabled")
    if not decision.confirm_processes_stopped or not decision.confirm_effects_reviewed:
        raise HTTPException(400, "Confirm stopped processes and reviewed business effects")
    if not decision.note.strip():
        raise HTTPException(400, "A review note is required")
    async with db_session(fenced=False) as s:
        changed = await s.execute(update(RecoveryExecution).where(RecoveryExecution.id == identity,
            RecoveryExecution.state == "review").values(state="resolved"))
        if not changed.rowcount:
            raise HTTPException(409, "Recovery decision is stale or already resolved")
        row = await s.get(RecoveryExecution, identity)
        run = await s.get(Run, row.run_id)
        new_id = None
        if decision.action == "retry_read_only":
            declaration = await s.get(RecoveryPolicy, row.run_id)
            case = await s.get(TestCase, row.case_id)
            if row.safety != "read_only" or (declaration and declaration.depth >= 1):
                raise HTTPException(409, "Only declared read-only tasks permit one recovery")
            if (not run or run.status == "cancelled" or not case or case.created_at != row.case_created_at
                    or await fingerprint(s, run, case) != row.fingerprint):
                raise HTTPException(409, "Original run/case changed or was cancelled")
            from app.outbox import add_run, record
            from app.scheduler import enqueue

            retry = Run(project_id=run.project_id, name=f"recovery of run {run.id}",
                case_ids=[row.case_id], concurrency=1, total_count=1,
                environment_id=run.environment_id, trigger="recovery", created_by=actor)
            await add_run(s, retry)
            await policy(s, retry.id, "read_only", source=identity, depth=1)
            await enqueue(s, retry)
            await record(s, retry, {"id": retry.id})
            new_id = retry.id
        row.retry_run_id = new_id
        from app.attempts import redact

        row.resolution = {"action": decision.action, "actor": actor, "note": redact(decision.note),
            "processes_stopped": True, "effects_reviewed": True,
            "at": str(await s.scalar(select(func.current_timestamp())))}
        await s.execute(update(DeliveryCase).where(DeliveryCase.run_id == row.run_id,
            DeliveryCase.case_id == row.case_id, DeliveryCase.state.in_(("running", "quarantined")))
            .values(state="error", error=row.reason))
        await s.execute(update(ScheduledCase).where(ScheduledCase.run_id == row.run_id,
            ScheduledCase.case_id == row.case_id, ScheduledCase.state.in_(("running", "quarantined")))
            .values(state="error", reason=row.reason))
    return {"execution_id": identity, "state": "resolved", "retry_run_id": new_id}


async def status(s, run_id=None):
    query = select(RecoveryExecution).order_by(RecoveryExecution.created_at.desc()).limit(100)
    if run_id is not None:
        query = query.where(RecoveryExecution.run_id == run_id)
    else:
        query = query.where(RecoveryExecution.state.in_(("active", "review")))
    rows = (await s.scalars(query)).all()
    runs = {r.id: r for r in await s.scalars(select(Run).where(Run.id.in_([x.run_id for x in rows])))}
    policies = {r.run_id: r for r in await s.scalars(select(RecoveryPolicy).where(
        RecoveryPolicy.run_id.in_([x.run_id for x in rows])))}
    declaration = await s.get(RecoveryPolicy, run_id) if run_id else None
    return {"enabled": get_settings().enable_worker_recovery,
        "safety": declaration.safety if declaration else "review", "limit": 100,
        "heartbeat_s": get_settings().recovery_heartbeat_s, "ttl_s": get_settings().recovery_ttl_s,
        "executions": [{"id": x.id, "run_id": x.run_id, "case_id": x.case_id,
            "project_id": runs[x.run_id].project_id if x.run_id in runs else None,
            "state": x.state, "safety": x.safety, "owner": x.owner,
            "retry_allowed": x.safety == "read_only" and x.state == "review" and
                (x.run_id not in policies or policies[x.run_id].depth < 1),
            "heartbeat_at": str(x.heartbeat_at), "expires_at": str(x.expires_at),
            "reason": x.reason, "retry_run_id": x.retry_run_id, "resolution": x.resolution} for x in rows]}


class Monitor:
    def __init__(self):
        self.task = None
        self.jobs = {}

    async def start(self):
        cfg = get_settings()
        if cfg.enable_worker_recovery and cfg.recovery_ttl_s < 3 * cfg.recovery_heartbeat_s:
            raise RuntimeError("Recovery TTL must be at least three heartbeat intervals")
        async with db_session(fenced=False) as s:
            live = await s.scalar(select(RecoveryExecution.id).where(
                RecoveryExecution.state.in_(("active", "review"))).limit(1))
            pending = await s.scalar(select(Run.id).where(Run.finished_at.is_(None),
                Run.id.in_(select(RecoveryPolicy.run_id))).limit(1))
            if (live or pending) and not cfg.enable_worker_recovery:
                raise RuntimeError("Resolve active B10 executions before disabling worker recovery")
        if cfg.enable_worker_recovery:
            from app.outbox import initialize

            await initialize()
            self.task = asyncio.create_task(self.loop())

    async def tick(self):
        await scan()
        from app.engine import execute_one_case, finalize_run, global_slot
        from app.models import RunSubmission

        async with db_session(fenced=False) as s:
            ids = (await s.scalars(select(Run.id).where(Run.finished_at.is_(None),
                (Run.id.in_(select(RecoveryExecution.run_id))) |
                (Run.id.in_(select(RecoveryPolicy.run_id)))))).all()
            standalone = (await s.scalars(select(RecoveryPolicy).join(Run, Run.id == RecoveryPolicy.run_id).where(
                Run.status.in_(("pending", "running")), Run.finished_at.is_(None),
                RecoveryPolicy.run_id.not_in(select(RunSubmission.run_id).where(RunSubmission.run_id.is_not(None))),
                RecoveryPolicy.run_id.not_in(select(ScheduledCase.run_id))))).all()
            starts = []
            for item in standalone:
                run = await s.get(Run, item.run_id)
                if run and run.status in {"pending", "running"}:
                    claimed = set(await s.scalars(select(RecoveryExecution.case_id).where(
                        RecoveryExecution.run_id == run.id)))
                    starts.extend((run.id, cid) for cid in run.case_ids if cid not in claimed)
        published = 0
        for rid, cid in starts:
            key = (rid, cid)
            if key in self.jobs or len(self.jobs) >= get_settings().max_global_concurrency:
                continue
            if get_settings().task_broker:
                from app.celery_app import run_case

                if published >= 8:
                    break
                await asyncio.wait_for(asyncio.to_thread(run_case.apply_async,
                    args=[rid, cid], retry=False), timeout=get_settings().recovery_cleanup_s)
                published += 1
            else:
                async def local_case(run_id, case_id):
                    async with global_slot():
                        return await execute_one_case(run_id, case_id)
                self.jobs[key] = asyncio.create_task(local_case(rid, cid))
        for rid, job in list(self.jobs.items()):
            if job.done():
                if not job.cancelled() and job.exception():
                    log.error("Recovery execution stopped: %s", type(job.exception()).__name__)
                del self.jobs[rid]
        for rid in ids:
            await finalize_run(rid)

    async def loop(self):
        while True:
            try:
                await self.tick()
            except Exception:
                log.exception("Worker recovery scan failed; ownership remains fail-closed")
            await asyncio.sleep(get_settings().recovery_scan_s)

    async def stop(self):
        tasks = [t for t in [self.task, *self.jobs.values()] if t]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
