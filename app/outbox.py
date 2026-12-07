"""B09 transactional submission, at-least-once delivery and single execution claim.

Running identities are never automatically made claimable again. B10 owns safe
worker recovery; this package keeps uncertain executions in quarantine instead.
"""
from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import logging
import uuid
from collections import Counter
from datetime import timedelta

from fastapi import HTTPException
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from app.config import get_settings
from app.db import db_session
from app.models import DeliveryCase, Run, RunResult, RunSubmission, ScheduledCase, SubmissionGate, TestCase

log = logging.getLogger(__name__)
UNSTARTED = ("pending", "publishing", "published")
LIVE = (*UNSTARTED, "running", "quarantined")
TERMINAL = ("completed", "cancelled", "error")


def delivery_mode():
    cfg = get_settings()
    return "fair" if cfg.enable_fair_scheduler else "celery" if cfg.task_broker else "local"


async def initialize():
    try:
        async with db_session() as s:
            if await s.get(SubmissionGate, 1) is None:
                s.add(SubmissionGate(id=1))
    except IntegrityError:
        async with db_session() as s:
            if await s.get(SubmissionGate, 1) is None:
                raise


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=True).encode()).hexdigest()


async def begin_submission(s, *, scope, body, key=None):
    from app.execution_admission import legacy_guard
    legacy_guard("submission")
    if not get_settings().enable_reliable_submission:
        return None, None
    if key is not None and (not key.strip() or len(key) > 200):
        raise HTTPException(400, "Idempotency-Key must contain 1..200 characters")
    # A transaction write also starts SQLite's real outer transaction before any
    # idempotency row is inserted; releasing a first SAVEPOINT must not commit it.
    changed = await s.execute(update(SubmissionGate).where(SubmissionGate.id == 1)
                              .values(revision=SubmissionGate.revision+1))
    if changed.rowcount != 1:
        raise HTTPException(503, "submission service not initialized", headers={"Retry-After": "5"})
    fingerprint = digest(body)
    key_hash = digest([scope, key]) if key is not None else None
    if key_hash:
        existing = await s.scalar(select(RunSubmission).where(RunSubmission.key_hash == key_hash))
        if existing:
            if existing.fingerprint != fingerprint:
                raise HTTPException(409, {"code": "IDEMPOTENCY_KEY_CONFLICT"})
            if await s.get(Run, existing.run_id) is None:
                raise HTTPException(410, {"code": "IDEMPOTENT_RUN_DELETED"})
            return existing, {**existing.response, "idempotent_replay": True}
    row = RunSubmission(id=uuid.uuid4().hex, key_hash=key_hash, fingerprint=fingerprint,
                        mode=delivery_mode())
    s.add(row)
    await s.flush()
    return row, None


async def begin_http(s, request, body):
    if not get_settings().enable_reliable_submission:
        return None, None
    from app import auth

    user = await auth.current_user(request)
    return await begin_submission(s, scope=[user.id if user else "anonymous", request.url.path],
                                  body=body, key=request.headers.get("Idempotency-Key"))


async def add_run(s, run):
    """SQLite ROWID reuse must not redirect retained message identities to new runs."""
    if s.bind.dialect.name == "sqlite":
        from app.models import CancellationCase, CancellationRequest, RecoveryExecution, RecoveryPolicy

        old_max = await s.scalar(select(func.max(RunSubmission.run_id)))
        recovery_max = max(await s.scalar(select(func.max(RecoveryExecution.run_id))) or 0,
                           await s.scalar(select(func.max(RecoveryPolicy.run_id))) or 0,
                           await s.scalar(select(func.max(CancellationCase.run_id))) or 0,
                           await s.scalar(select(func.max(CancellationRequest.run_id))) or 0)
        if get_settings().enable_reliable_submission or get_settings().enable_worker_recovery or get_settings().enable_cancel_propagation or old_max is not None or recovery_max:
            changed = await s.execute(update(SubmissionGate).where(SubmissionGate.id == 1)
                                      .values(revision=SubmissionGate.revision+1))
            if not changed.rowcount:
                raise HTTPException(503, "submission service not initialized")
            current = await s.scalar(select(func.max(Run.id))) or 0
            old_max = await s.scalar(select(func.max(RunSubmission.run_id))) or 0
            recovery_max = max(await s.scalar(select(func.max(RecoveryExecution.run_id))) or 0,
                               await s.scalar(select(func.max(RecoveryPolicy.run_id))) or 0,
                               await s.scalar(select(func.max(CancellationCase.run_id))) or 0,
                               await s.scalar(select(func.max(CancellationRequest.run_id))) or 0)
            run.id = max(current, old_max, recovery_max)+1
    s.add(run)
    await s.flush()


async def record(s, run, response, submission=None):
    if not get_settings().enable_reliable_submission:
        return response
    if submission is None:
        submission, _ = await begin_submission(s, scope=["internal", run.trigger],
                                                body={"run_id": run.id})
    submission.run_id = run.id
    result = {**response, "submission_id": submission.id, "delivery_status": "accepted"}
    submission.response = result
    for cid in dict.fromkeys(run.case_ids):
        case = await s.get(TestCase, cid)
        s.add(DeliveryCase(submission_id=submission.id, run_id=run.id, case_id=cid,
            case_created_at=case.created_at if case else None, mode=submission.mode,
            state="published" if submission.mode == "fair" else "pending"))
    await s.flush()
    return result


async def claim_execution(run_id, case_id):
    """None = legacy run; False = managed duplicate/cancelled; tuple = sole owner."""
    async with db_session() as s:
        row = await s.scalar(select(DeliveryCase).where(DeliveryCase.run_id == run_id,
                                                       DeliveryCase.case_id == case_id))
        if row is None:
            managed = await s.scalar(select(RunSubmission.id).where(RunSubmission.run_id == run_id))
            return False if managed else None
        token = uuid.uuid4().hex
        runnable = select(Run.id).where(Run.id == run_id, Run.status.in_(("pending", "running")))
        same_case = select(TestCase.id).where(TestCase.id == case_id,
                                              TestCase.created_at == row.case_created_at)
        changed = await s.execute(update(DeliveryCase).where(DeliveryCase.id == row.id,
            DeliveryCase.state.in_(UNSTARTED), DeliveryCase.run_id.in_(runnable),
            DeliveryCase.case_id.in_(same_case)
        ).values(state="running", execution_token=token, error=None))
        return (row.id, token) if changed.rowcount == 1 else False


async def finish_execution(claim, *, interrupted=False):
    if not claim:
        return
    ticket_id, token = claim
    async with db_session() as s:
        row = await s.get(DeliveryCase, ticket_id)
        if row is None:
            return
        result = await s.scalar(select(RunResult).where(RunResult.run_id == row.run_id,
            RunResult.case_id == row.case_id).order_by(RunResult.id.desc()).limit(1))
        interrupted = interrupted or bool(result and result.error in {
            "browser_cleanup_unconfirmed", "ACCOUNT_CLEANUP_UNCONFIRMED", "MODEL_QUOTA_CLEANUP_UNCONFIRMED"})
        changed = await s.execute(update(DeliveryCase).where(DeliveryCase.id == ticket_id,
            DeliveryCase.execution_token == token, DeliveryCase.state == "running"
        ).values(state="quarantined" if interrupted else "completed",
                 error="OUTBOX_EXECUTION_INTERRUPTED" if interrupted else None))
        if changed.rowcount and not interrupted:
            from app.scheduler import terminal_result

            row = await s.get(DeliveryCase, ticket_id)
            run = await s.get(Run, row.run_id)
            await terminal_result(s, row, "OUTBOX_CANCELLED" if run and run.status == "cancelled"
                                  else "OUTBOX_EXECUTION_NO_RESULT")


async def execute_message(ticket_id):
    from app.engine import execute_one_case

    async with db_session() as s:
        row = await s.get(DeliveryCase, ticket_id)
        if row is None or row.mode != "celery":
            return "ignored"
        run_id, case_id = row.run_id, row.case_id
    return await execute_one_case(run_id, case_id)


async def status(s, run_id=None):
    query = select(DeliveryCase)
    if run_id is not None:
        query = query.where(DeliveryCase.run_id == run_id)
    else:
        query = query.where(DeliveryCase.state.in_(LIVE))
    rows = (await s.scalars(query.order_by(DeliveryCase.id))).all()
    counts = Counter(row.state for row in rows)
    submission = await s.scalar(select(RunSubmission).where(RunSubmission.run_id == run_id)) if run_id else None
    return {"enabled": get_settings().enable_reliable_submission, "managed": bool(rows),
            "submission_id": submission.id if submission else None,
            "mode": submission.mode if submission else delivery_mode(), "counts": dict(counts),
            "pending": sum(counts[x] for x in UNSTARTED), "running": counts["running"],
            "quarantined": counts["quarantined"],
            "cases": [{"id": row.id, "run_id": row.run_id, "case_id": row.case_id,
                       "state": row.state, "attempts": row.attempts, "error": row.error,
                       **({"execution_token": row.execution_token} if run_id is None else {})}
                      for row in rows]}


async def resolve_interrupted(ticket_id, token):
    from app.execution_admission import legacy_guard
    legacy_guard("legacy_recovery")
    """Offline only: close uncertain execution without ever granting a new claim."""
    from app.scheduler import terminal_result

    async with db_session() as s:
        row = await s.get(DeliveryCase, ticket_id)
        if row is None or not token:
            raise ValueError("OUTBOX_OWNERSHIP_MISMATCH")
        changed = await s.execute(update(DeliveryCase).where(DeliveryCase.id == ticket_id,
            DeliveryCase.execution_token == token,
            DeliveryCase.state.in_(("running", "quarantined"))
        ).values(state="error", error="OUTBOX_EXECUTION_INTERRUPTED"))
        if not changed.rowcount:
            raise ValueError("OUTBOX_OWNERSHIP_MISMATCH")
        await terminal_result(s, row, "OUTBOX_EXECUTION_INTERRUPTED")
        from app.attempts import interrupt_attempts

        result_ids = select(RunResult.id).where(RunResult.run_id == row.run_id,
                                                RunResult.case_id == row.case_id)
        await interrupt_attempts(s, result_ids, "OUTBOX_EXECUTION_INTERRUPTED")


async def cancel_unstarted():
    from app.scheduler import terminal_result

    async with db_session() as s:
        rows = (await s.scalars(select(DeliveryCase).where(DeliveryCase.state.in_(UNSTARTED)))).all()
        for row in rows:
            run = await s.get(Run, row.run_id)
            same_case = await s.scalar(select(TestCase.id).where(TestCase.id == row.case_id,
                                                                TestCase.created_at == row.case_created_at))
            scheduled = await s.scalar(select(ScheduledCase).where(ScheduledCase.run_id == row.run_id,
                ScheduledCase.case_id == row.case_id)) if row.mode == "fair" else None
            reason = scheduled.reason if scheduled and scheduled.state in {"error", "cancelled"} else None
            if (reason or run is None or run.status in {"cancelled", "completed", "failed"} or same_case is None):
                reason = reason or ("OUTBOX_CASE_DELETED" if same_case is None else "OUTBOX_CANCELLED")
                changed = await s.execute(update(DeliveryCase).where(DeliveryCase.id == row.id,
                    DeliveryCase.state.in_(UNSTARTED)).values(state="cancelled", error=reason))
                if changed.rowcount and same_case is not None:
                    await terminal_result(s, row, reason)
                if changed.rowcount and scheduled and scheduled.state == "queued":
                    scheduled.state, scheduled.reason = "cancelled", reason
        fair_interrupted = select(ScheduledCase.id).where(ScheduledCase.state == "quarantined",
            ScheduledCase.run_id == DeliveryCase.run_id, ScheduledCase.case_id == DeliveryCase.case_id).exists()
        await s.execute(update(DeliveryCase).where(DeliveryCase.mode == "fair", DeliveryCase.state == "running",
            fair_interrupted).values(state="quarantined", error="OUTBOX_EXECUTION_INTERRUPTED"))


class Relay:
    def __init__(self, publisher=None):
        self.jobs = set()
        self.loop_task = None
        self.lock = None
        self.publisher = publisher or publish

    async def start(self):
        await initialize()
        cfg = get_settings()
        async with db_session() as s:
            modes = (await s.scalars(select(DeliveryCase.mode).where(DeliveryCase.state.in_(LIVE)).distinct())).all()
            if modes and (not cfg.enable_reliable_submission or any(m != delivery_mode() for m in modes)):
                raise RuntimeError("Drain B09 deliveries before disabling or changing delivery mode")
        if not cfg.enable_reliable_submission:
            return
        if delivery_mode() == "local":
            self.lock = open(cfg.outbox_lock_path, "a")
            try:
                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                self.lock.close()
                raise RuntimeError("B09 local delivery requires one API process per database") from None
            async with db_session() as s:
                await s.execute(update(DeliveryCase).where(DeliveryCase.mode == "local",
                    DeliveryCase.state == "running").values(state="quarantined", error="OUTBOX_EXECUTION_INTERRUPTED"))
        self.loop_task = asyncio.create_task(self.loop())

    async def next_delivery(self, mode):
        async with db_session() as s:
            now = await s.scalar(select(func.current_timestamp()))
            row = await s.scalar(select(DeliveryCase).where(DeliveryCase.mode == mode,
                DeliveryCase.state.in_(UNSTARTED), DeliveryCase.next_at <= now
            ).order_by(DeliveryCase.id).limit(1))
            if row is None:
                return None
            token = uuid.uuid4().hex
            changed = await s.execute(update(DeliveryCase).where(DeliveryCase.id == row.id,
                DeliveryCase.state == row.state, DeliveryCase.next_at <= now
            ).values(state="publishing", publish_token=token, attempts=DeliveryCase.attempts+1,
                     next_at=now+timedelta(seconds=get_settings().outbox_publish_lease_s)))
            return (row.id, token, row.run_id, row.case_id) if changed.rowcount else None

    async def deliver(self, item, *, local=False):
        ticket_id, token, run_id, case_id = item
        error = None
        if not local:
            try:
                await asyncio.wait_for(self.publisher(ticket_id), timeout=get_settings().outbox_publish_timeout_s)
            except Exception:
                error = "OUTBOX_PUBLISH_UNCONFIRMED"
        async with db_session() as s:
            row = await s.get(DeliveryCase, ticket_id)
            now = await s.scalar(select(func.current_timestamp()))
            delay = min(get_settings().outbox_retry_max_s, 2 ** min(row.attempts, 8)) if error else get_settings().outbox_redelivery_s
            await s.execute(update(DeliveryCase).where(DeliveryCase.id == ticket_id,
                DeliveryCase.state == "publishing", DeliveryCase.publish_token == token
            ).values(state="pending" if error else "published", error=error,
                     next_at=now+timedelta(seconds=delay)))
        if local:
            from app.engine import execute_one_case

            await execute_one_case(run_id, case_id)

    async def finalize(self):
        from app.engine import finalize_run

        async with db_session() as s:
            live = select(DeliveryCase.run_id).where(DeliveryCase.state.in_(LIVE))
            ids = (await s.scalars(select(Run.id).where(Run.finished_at.is_(None),
                Run.id.in_(select(RunSubmission.run_id)), Run.id.not_in(live)))).all()
        for rid in ids:
            await finalize_run(rid)

    async def tick(self):
        await cancel_unstarted()
        mode = delivery_mode()
        limit = get_settings().outbox_local_capacity if mode == "local" else 8
        if get_settings().enable_capacity_management and mode == "local":
            from app.capacity import status

            capacity = await status()
            limit = 0 if capacity["draining"] else capacity["effective"]
        if mode != "fair":
            while len(self.jobs) < limit:
                item = await self.next_delivery(mode)
                if item is None:
                    break
                job = asyncio.create_task(self.deliver(item, local=mode == "local"))
                self.jobs.add(job)
                job.add_done_callback(self.jobs.discard)
                job.add_done_callback(self.report_error)
        await self.finalize()

    @staticmethod
    def report_error(task):
        if not task.cancelled() and task.exception():
            log.error("Outbox delivery task failed; durable identity retained", exc_info=task.exception())

    async def loop(self):
        while True:
            try:
                await self.tick()
            except Exception:
                log.exception("Outbox tick failed; durable deliveries retained")
            await asyncio.sleep(.5)

    async def stop(self):
        if self.loop_task:
            self.loop_task.cancel()
            await asyncio.gather(self.loop_task, return_exceptions=True)
        jobs = list(self.jobs)
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        if self.lock:
            self.lock.close()


async def publish(ticket_id):
    from app.celery_app import run_outbox_case

    await asyncio.to_thread(run_outbox_case.apply_async, args=[ticket_id],
                            task_id=f"tracecase-delivery-{ticket_id}", retry=False, ignore_result=True)
