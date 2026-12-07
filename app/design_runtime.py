"""Durable role dispatch with heartbeat, cancellation, and explicit failure states."""
import asyncio

from app.execution_runtime import get_work as _get_work
from sqlalchemy import func, select

from app import product_assets as a, workflows as w, workflow_queue as q
from app.config import get_settings
from app.db import db_session
from app.models import WorkflowDispatch


def handler(task):
    if task.role == "verification" and task.mode == "verify":
        return "verification.v1"
    if task.role == "operation" and task.mode == "execute":
        return "execution.v1"
    if task.role == "operation" and task.mode == "survey":
        return "survey.v1"
    if task.role in {"requirements", "design"}:
        return "generation.v1"
    raise a.DeliveryError("REAL_AGENT_HANDLER_NOT_DELIVERED", 423)


async def enqueue(session, pid, sid):
    a.require(get_settings().enable_delivery_queue, "DELIVERY_QUEUE_DISABLED", 423)
    current = await q.gate(session)
    task, flow = await w.stage(session, pid, sid)
    await w.validate_inputs(session, task, pid)
    w.contracts.verify_capabilities(w.envelope_for(task))
    from app.workflow_budget import check
    await check(session, flow, task)
    name = handler(task)
    work = await _get_work(session, task.id)
    if work and work.work_descriptor.get("fixture"):
        a.require(get_settings().delivery_queue_fixture_enabled, "DAG_FIXTURE_DISABLED")
        name = "dag.fixture.v1"
    if name == "execution.v1":
        a.require(get_settings().delivery_execution_enabled, "DELIVERY_EXECUTION_DISABLED", 423)
    if name == "generation.v1":
        a.require(get_settings().delivery_generation_enabled, "DELIVERY_GENERATION_DISABLED", 423)
    if work and work.work_descriptor.get("explanation_origin"):
        a.require(get_settings().delivery_generation_enabled, "DELIVERY_GENERATION_DISABLED", 423)
    previous = await session.scalar(select(WorkflowDispatch).where(WorkflowDispatch.stage_id == sid)
        .order_by(WorkflowDispatch.generation.desc()).limit(1))
    if previous and task.state != "queued":
        a.require(previous.handler == name, "DISPATCH_HANDLER_CONFLICT")
        return previous
    a.require(task.state == "queued", "STAGE_NOT_QUEUED")
    if previous and previous.state in q.UNSTARTED:
        a.require(previous.handler == name, "DISPATCH_HANDLER_CONFLICT")
        return previous
    a.require(not previous or previous.state not in ("running", "cancelling", "unknown"), "DISPATCH_OWNER_UNKNOWN")
    count = await session.scalar(select(func.count()).select_from(WorkflowDispatch).where(WorkflowDispatch.state.in_(q.ACTIVE)))
    a.require(count < current.configuration["backlog_limit"], "DELIVERY_BACKLOG_FULL", 429)
    ticket = WorkflowDispatch(id=a.identity(), stage_id=sid, generation=previous.generation + 1 if previous else 1,
        epoch=current.epoch, queue="browser" if name in {"survey.v1", "execution.v1", "dag.fixture.v1"} else "generation", handler=name, payload={}, state="pending")
    session.add(ticket)
    await session.flush()
    w.event(session, flow, "dispatch_created", "system:queue", {"dispatch_id": ticket.id, "handler": name}, task)
    return ticket


async def run(ticket_id, sid, pid, owner, name):
    async def work():
        if name == "execution.v1":
            async with db_session(fenced=False) as session:
                execution = await _get_work(session, sid)
                scripted = execution and execution.work_descriptor.get("regression_script_id")
            if scripted:
                from app.execution_operation import run
                from app.regression_scripts import decide
                return await run(pid, sid, owner, decision_runner=decide)
            from app.pi_jev_operation import run as operate
            return await operate(pid, sid, owner)
        if name == "dag.fixture.v1":
            from app.execution_dag import fixture
            return await fixture(pid, sid, owner)
        if name == "verification.v1":
            async with db_session(fenced=False) as session:
                record = await _get_work(session, sid)
                supplement = record and record.work_descriptor.get("origin_stage_id")
                explanation = record and record.work_descriptor.get("explanation_origin")
            if explanation:
                from app.verification_explanation import run as explain
                return await explain(pid, sid, owner)
            if supplement:
                from app.execution_recovery import observe
                return await observe(pid, sid, owner)
            from app.execution_runtime import verify
            return await verify(pid, sid, owner)
        if name == "survey.v1":
            from app.survey import run as survey
            return await survey(pid, sid, owner)
        from app.design_generation import run as generate
        return await generate(pid, sid, owner)

    job = asyncio.create_task(work())
    try:
        while not job.done():
            done, _ = await asyncio.wait({job}, timeout=1)
            if done:
                break
            cancelling = False
            async with db_session(fenced=False) as session:
                await q.gate(session)
                ticket = await session.get(WorkflowDispatch, ticket_id)
                cancelling = ticket.state == "cancelling"
                try:
                    await w.heartbeat(session, pid, sid, owner, lease_seconds=get_settings().delivery_lease_s)
                except a.DeliveryError as error:
                    if str(error) != "STAGE_OWNERSHIP_LOST":
                        raise
                    # The job commits its terminal state before browser cleanup finishes.
                    session.expire_all()
                    settled, _ = await w.stage(session, pid, sid)
                    if settled.owner is not None or settled.state not in {"completed", "waiting_human", "needs_verification"}:
                        raise
            if cancelling:
                # Browser/Pi cleanup writes its own evidence. Never await it
                # while holding the queue's SQL write gate.
                job.cancel()
                try:
                    await job
                except asyncio.CancelledError:
                    pass
                except Exception:
                    # Cleanup failure leaves the ticket/leases protected for
                    # normal lost-worker recovery; do not acknowledge success.
                    raise
                async with db_session(fenced=False) as session:
                    await q.gate(session)
                    ticket = await session.get(WorkflowDispatch, ticket_id)
                    await q.acknowledge_cancel(session, pid, sid, owner, ticket)
                    return ticket.state
        try:
            await job
        except Exception as exc:
            code = (str(exc) if isinstance(exc, a.DeliveryError) else "MODEL_REQUEST_TIMEOUT_OUTCOME_UNKNOWN"
                if isinstance(exc, TimeoutError) else "AGENT_OUTPUT_INVALID_OR_PROVIDER_FAILED")
            async with db_session(fenced=False) as session:
                await q.gate(session)
                task, flow = await w.stage(session, pid, sid)
                w.owned(task, owner)
                ticket = await session.get(WorkflowDispatch, ticket_id)
                from app.execution_recovery import quarantine
                if await quarantine(session, pid, sid, owner, code, ticket):
                    return "needs_verification"
                await w.transition(session, task, "blocked", "system:runtime", flow, expected=task.revision,
                    owner=owner, reason=code)
                from app.execution_dag import finish
                await finish(session, sid, "blocked")
                ticket.state, ticket.error = "blocked", code
            return "blocked"
        async with db_session(fenced=False) as session:
            await q.gate(session)
            task, _ = await w.stage(session, pid, sid)
            ticket = await session.get(WorkflowDispatch, ticket_id)
            a.require(task.state in {"completed", "waiting_human", "needs_verification"}, "AGENT_DID_NOT_FINISH")
            ticket.state = task.state
        return ticket.state
    finally:
        if not job.done():
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)
