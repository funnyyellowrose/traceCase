"""B06 single-owner local scheduler. Admission is serialized in the database.

Only the owner may dispatch or finalize tickets. A process lock prevents a second
local dispatcher; interrupted active tickets retain their capacity in quarantine.
"""
from __future__ import annotations

import asyncio
import fcntl
import logging
from collections import Counter
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import select, update

from app.config import get_settings
from app.db import db_session
from app.models import Run, RunResult, ScheduledCase, SchedulerState, TestCase

log = logging.getLogger(__name__)
ACTIVE = {"running", "quarantined"}
LIVE = ACTIVE | {"queued"}


async def initialize():
    async with db_session() as s:
        if await s.get(SchedulerState, 1) is None:
            s.add(SchedulerState(id=1))


async def gate(s):
    # The write obtains a transaction lock on SQLite and a row lock on PostgreSQL.
    changed = await s.execute(update(SchedulerState).where(SchedulerState.id == 1)
                              .values(revision=SchedulerState.revision + 1))
    if changed.rowcount != 1:
        raise HTTPException(503, "scheduler not initialized", headers={"Retry-After": "5"})


async def enqueue(s, run):
    from app.execution_admission import legacy_guard
    legacy_guard("legacy_scheduler")
    if not get_settings().enable_fair_scheduler:
        return
    await gate(s)
    cfg = get_settings()
    rows = (await s.execute(select(ScheduledCase.project_id).where(
        ScheduledCase.state == "queued"))).scalars().all()
    count = len(set(run.case_ids))
    if (len(rows) + count > cfg.scheduler_queue_limit or
            rows.count(run.project_id) + count > cfg.scheduler_project_queue_limit):
        raise HTTPException(429, {"code": "SCHEDULER_QUEUE_FULL",
                                "message": "排队容量已满，请稍后重试"},
                            headers={"Retry-After": "5"})
    s.add_all([ScheduledCase(run_id=run.id, project_id=run.project_id, case_id=cid)
               for cid in dict.fromkeys(run.case_ids)])


async def queue_status(s, run_id=None):
    query = select(ScheduledCase)
    if run_id is not None:
        query = query.where(ScheduledCase.run_id == run_id)
    else:
        query = query.where(ScheduledCase.state.in_(LIVE))
    rows = (await s.execute(query)).scalars().all()
    counts = Counter(x.state for x in rows)
    now = datetime.now(UTC)
    waits = [(now - x.created_at.replace(tzinfo=UTC)).total_seconds()
             for x in rows if x.state == "queued"]
    cfg = get_settings()
    capacity = cfg.scheduler_capacity
    if cfg.enable_capacity_management:
        from app.models import BrowserPool

        pool = await s.get(BrowserPool, 1)
        capacity = pool.capacity if pool else 2
    return {"enabled": cfg.enable_fair_scheduler, "managed": bool(rows),
            "queued": counts["queued"], "running": counts["running"],
            "quarantined": counts["quarantined"], "oldest_wait_s": round(max(waits, default=0), 1),
            "capacity": capacity, "project_capacity": cfg.scheduler_project_capacity,
            "queue_limit": cfg.scheduler_queue_limit,
            "project_queue_limit": cfg.scheduler_project_queue_limit,
            "queue_timeout_s": cfg.scheduler_queue_timeout_s,
            "projects": {str(pid): dict(Counter(x.state for x in rows if x.project_id == pid))
                         for pid in sorted({x.project_id for x in rows})}}


async def terminal_result(s, ticket, reason):
    run = await s.get(Run, ticket.run_id)
    case = await s.get(TestCase, ticket.case_id)
    if not run or not case:
        return
    result = (await s.execute(select(RunResult).where(
        RunResult.run_id == ticket.run_id, RunResult.case_id == ticket.case_id))).scalars().first()
    if result is None:
        result = RunResult(run_id=ticket.run_id, case_id=ticket.case_id,
                           status="error", error=reason, attempts=0)
        s.add(result)
    elif result.status == "running":
        result.status, result.error = "error", reason
    else:
        return
    from app.diagnosis import build_diagnosis

    await s.flush()
    result.diagnosis = build_diagnosis(result, code=reason, phase="setup")


async def claim():
    """One grant per call, round robin eligible projects, FIFO within each project."""
    cfg = get_settings()
    managed_capacity = None
    if cfg.enable_capacity_management:
        from app.capacity import status

        managed_capacity = await status()
    async with db_session() as s:
        await gate(s)
        state = await s.get(SchedulerState, 1)
        rows = (await s.execute(select(ScheduledCase).where(
            ScheduledCase.state.in_(LIVE)).order_by(ScheduledCase.id))).scalars().all()
        active = [x for x in rows if x.state in ACTIVE]
        projects = Counter(x.project_id for x in active)
        runs = Counter(x.run_id for x in active)
        now = datetime.now(UTC)
        eligible = {}
        for ticket in rows:
            if ticket.state != "queued":
                continue
            run = await s.get(Run, ticket.run_id)
            age = (now - ticket.created_at.replace(tzinfo=UTC)).total_seconds()
            reason = None
            if not run or run.status in {"cancelled", "failed", "completed"}:
                reason = "SCHEDULER_CANCELLED"
            elif await s.get(TestCase, ticket.case_id) is None:
                reason = "SCHEDULER_CASE_DELETED"
            elif age >= cfg.scheduler_queue_timeout_s:
                reason = "SCHEDULER_QUEUE_TIMEOUT"
            if reason:
                ticket.state, ticket.reason = "cancelled" if "CANCELLED" in reason else "error", reason
                await terminal_result(s, ticket, reason)
                continue
            if (projects[ticket.project_id] < cfg.scheduler_project_capacity and
                    runs[ticket.run_id] < max(1, run.concurrency)):
                eligible.setdefault(ticket.project_id, ticket)
        limit = managed_capacity["effective"] if managed_capacity else cfg.scheduler_capacity
        if (managed_capacity and managed_capacity["draining"]) or len(active) >= limit or not eligible:
            return None
        ids = sorted(eligible)
        pid = next((pid for pid in ids if pid > state.cursor), ids[0])
        ticket = eligible[pid]
        ticket.state = "running"
        state.cursor = pid
        return ticket.id, ticket.run_id, ticket.case_id


class Scheduler:
    def __init__(self):
        self.jobs = set()
        self.loop_task = None
        self.lock = None

    async def start(self):
        if get_settings().task_broker:
            raise RuntimeError("B06 currently supports local execution only; disable Redis or B06")
        self.lock = open(get_settings().scheduler_lock_path, "a")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.lock.close()
            raise RuntimeError("B06 requires one local API worker per database") from None
        await initialize()
        async with db_session() as s:
            await s.execute(update(ScheduledCase).where(ScheduledCase.state == "running")
                            .values(state="quarantined", reason="SCHEDULER_PROCESS_INTERRUPTED"))
        self.loop_task = asyncio.create_task(self.loop())

    async def execute(self, ticket_id, run_id, case_id):
        from app.engine import execute_one_case
        try:
            await execute_one_case(run_id, case_id)
        except asyncio.CancelledError:
            # Cleanup certainty depends on browser supervision. Preserve the slot.
            async with db_session() as s:
                ticket = await s.get(ScheduledCase, ticket_id)
                ticket.state, ticket.reason = "quarantined", "SCHEDULER_PROCESS_INTERRUPTED"
            raise
        except Exception:
            log.exception("Scheduled execution failed (ticket %s)", ticket_id)
        async with db_session() as s:
            ticket = await s.get(ScheduledCase, ticket_id)
            if ticket and ticket.state == "running":
                await terminal_result(s, ticket, "SCHEDULER_EXECUTION_INTERRUPTED")
                ticket.state = "completed"

    async def finalize(self):
        from app.engine import finalize_run
        async with db_session() as s:
            managed = select(ScheduledCase.run_id)
            live = select(ScheduledCase.run_id).where(ScheduledCase.state.in_(LIVE))
            ids = (await s.execute(select(Run.id).where(Run.id.in_(managed),
                Run.id.not_in(live), Run.finished_at.is_(None)))).scalars().all()
        for rid in ids:
            await finalize_run(rid)

    async def loop(self):
        while True:
            try:
                while ticket := await claim():
                    job = asyncio.create_task(self.execute(*ticket))
                    self.jobs.add(job)
                    job.add_done_callback(self.jobs.discard)
                    job.add_done_callback(self.report_error)
                await self.finalize()
            except Exception:
                log.exception("Scheduler tick failed; admission remains closed")
            await asyncio.sleep(.25)

    @staticmethod
    def report_error(task):
        if not task.cancelled() and task.exception():
            log.error("Scheduler job failed; its ticket retains capacity", exc_info=task.exception())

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
