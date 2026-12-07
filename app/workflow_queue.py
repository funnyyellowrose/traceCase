"""Database-authoritative outbox and cross-worker admission for the new workflow."""
import asyncio
from datetime import UTC, datetime
import logging
import os
import socket

from pydantic import Field
from sqlalchemy import func, select, update

from app.config import get_settings
from app.db import db_session
from app.models import WorkflowQueueGate, WorkflowDispatch, WorkflowStage, WorkflowInstance, DeliveryServiceJob
from app.product_assets import DeliveryError, Input, identity, require
from app import workflows as w

QUEUES = {name: "tp.delivery." + name for name in ("generation", "browser", "control")}
UNSTARTED = ("pending", "publishing", "published")
ACTIVE = (*UNSTARTED, "running", "cancelling", "unknown")
log = logging.getLogger(__name__)


class CapacityInput(Input):
    expected_revision: int = Field(ge=1)
    global_limit: int = Field(ge=1, le=10000)
    project_limit: int = Field(ge=1, le=10000)
    browser_limit: int = Field(ge=0, le=10000)
    backlog_limit: int = Field(ge=1, le=100000)
    paused: bool
    model_limit: int = Field(default=4, ge=1, le=10000)
    model_rpm: int = Field(default=120, ge=1, le=100000)
    model_token_limit: int = Field(default=10000000, ge=1, le=1000000000)
    batch_limit: int = Field(default=500, ge=1, le=100000)
    collaboration_limit: int = Field(default=100, ge=1, le=100000)


class FixtureInput(Input):
    queue: str = Field(pattern=r"^(generation|browser)$", default="generation")
    wait_ms: int = Field(default=100, ge=0, le=10000)


def initial_configuration():
    cfg = get_settings()
    return {"global_limit": cfg.delivery_queue_capacity, "project_limit": cfg.delivery_project_capacity,
            "browser_limit": cfg.delivery_browser_capacity, "backlog_limit": cfg.delivery_backlog_limit, "paused": False}


async def initialize():
    async with db_session(fenced=False) as session:
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert
        from sqlalchemy.dialects.postgresql import insert as postgres_insert
        insert = sqlite_insert if session.bind.dialect.name == "sqlite" else postgres_insert
        await session.execute(insert(WorkflowQueueGate).values(id=1, epoch=identity(), revision=1,
            configuration=initial_configuration()).on_conflict_do_nothing(index_elements=["id"]))


async def gate(session):
    changed = await session.execute(update(WorkflowQueueGate).where(WorkflowQueueGate.id == 1).values(
        revision=WorkflowQueueGate.revision).execution_options(synchronize_session=False))
    require(changed.rowcount == 1, "DELIVERY_QUEUE_NOT_INITIALIZED", 503)
    row = await session.get(WorkflowQueueGate, 1, populate_existing=True)
    return row


async def configure(session, body):
    row = await gate(session)
    require(row.revision == body.expected_revision, "QUEUE_CONFIGURATION_CONFLICT")
    before = dict(row.configuration)
    row.configuration = body.model_dump(exclude={"expected_revision"})
    row.revision += 1
    from app.models import AppSetting
    import json
    key = "delivery_capacity_history"
    history = await session.get(AppSetting, key)
    events = json.loads(history.value) if history else []
    events = [*events, {"before": before, "after": row.configuration, "revision": row.revision,
        "at": datetime.now(UTC).isoformat()}][-100:]
    if history:
        history.value = json.dumps(events)
    else:
        session.add(AppSetting(key=key, value=json.dumps(events), secret=False))
    return row


def limits(configuration):
    return CapacityInput(expected_revision=1, **configuration).model_dump(exclude={"expected_revision"})


async def collaboration(session, user_id):
    import json
    from app.models import AppSetting
    row = await gate(session)
    policy = limits(row.configuration)
    key = "delivery_online_users"
    record = await session.get(AppSetting, key)
    current = datetime.now(UTC).timestamp()
    users = {k: v for k, v in (json.loads(record.value) if record else {}).items() if current - v < 300}
    identity = str(user_id)
    require(identity in users or len(users) < policy["collaboration_limit"], "COLLABORATION_LIMIT", 429)
    users[identity] = current
    if record:
        record.value = json.dumps(users)
    else:
        session.add(AppSetting(key=key, value=json.dumps(users), secret=False))


async def reserve_model_capacity(session, allowance):
    from datetime import timedelta
    from app.models import WorkflowModelCall
    row = await gate(session)
    cfg = limits(row.configuration)
    running, tokens = (await session.execute(select(func.count(), func.coalesce(func.sum(WorkflowModelCall.allowance), 0))
        .where(WorkflowModelCall.state == "reserved"))).one()
    recent = await session.scalar(select(func.count()).select_from(WorkflowModelCall).where(
        WorkflowModelCall.created_at >= datetime.now(UTC) - timedelta(seconds=60)))
    require(running < cfg["model_limit"], "MODEL_CONCURRENCY_LIMIT", 429)
    require(recent < cfg["model_rpm"], "MODEL_RATE_LIMIT", 429)
    require(tokens + allowance <= cfg["model_token_limit"], "MODEL_INFLIGHT_TOKEN_LIMIT", 429)


async def has_capacity(session, configuration, pid, queue):
    active = (await session.execute(select(WorkflowDispatch, func.coalesce(WorkflowInstance.project_id, DeliveryServiceJob.project_id)).outerjoin(WorkflowStage,
        WorkflowStage.id == WorkflowDispatch.stage_id).outerjoin(WorkflowInstance, WorkflowInstance.id == WorkflowStage.workflow_id)
        .outerjoin(DeliveryServiceJob, DeliveryServiceJob.id == WorkflowDispatch.service_id)
        .where(WorkflowDispatch.state.in_(("running", "cancelling", "unknown"))))).all()
    active = [(ticket, project) for ticket, project in active if not (ticket.state == "unknown"
        and ticket.payload.get("capacity_released_after_stopped") is True)]
    return (not configuration["paused"] and len(active) < configuration["global_limit"]
            and sum(p == pid for _, p in active) < configuration["project_limit"]
            and (queue != "browser" or sum(t.queue == "browser" for t, _ in active)
                 < min(configuration["browser_limit"], max(0, configuration["global_limit"] - 1))))


async def target(session, ticket):
    if ticket.service_id:
        job = await session.get(DeliveryServiceJob, ticket.service_id)
        return job, job.project_id
    task = await session.get(WorkflowStage, ticket.stage_id)
    flow = await session.get(WorkflowInstance, task.workflow_id)
    return task, flow.project_id


def target_condition(ticket):
    return (WorkflowDispatch.service_id == ticket.service_id if ticket.service_id
            else WorkflowDispatch.stage_id == ticket.stage_id)


def successor(ticket, epoch):
    return WorkflowDispatch(id=identity(), stage_id=ticket.stage_id, service_id=ticket.service_id,
        generation=ticket.generation + 1, epoch=epoch, queue=ticket.queue,
        handler=ticket.handler, payload=ticket.payload, state="pending")


async def enqueue(session, pid, sid, body):
    require(get_settings().enable_delivery_queue, "DELIVERY_QUEUE_DISABLED", 423)
    require(get_settings().delivery_queue_fixture_enabled, "REAL_AGENT_HANDLER_NOT_DELIVERED", 423)
    row = await gate(session)
    task, flow = await w.stage(session, pid, sid)
    require(task.state == "queued", "STAGE_NOT_QUEUED")
    await w.validate_inputs(session, task, pid)
    w.contracts.verify_capabilities(w.envelope_for(task))
    from app.workflow_budget import check
    await check(session, flow, task)
    previous = await session.scalar(select(WorkflowDispatch).where(WorkflowDispatch.stage_id == sid)
        .order_by(WorkflowDispatch.generation.desc()).limit(1))
    if previous and previous.state in UNSTARTED:
        require(previous.payload == body.model_dump(), "DISPATCH_ALREADY_EXISTS_WITH_DIFFERENT_INPUT")
        return previous
    count = await session.scalar(select(func.count()).select_from(WorkflowDispatch).where(WorkflowDispatch.state.in_(ACTIVE)))
    require(count < row.configuration["backlog_limit"], "DELIVERY_BACKLOG_FULL", 429)
    ticket = WorkflowDispatch(id=identity(), stage_id=sid, generation=previous.generation + 1 if previous else 1,
        epoch=row.epoch, queue=body.queue, handler="fixture.v1", payload=body.model_dump(), state="pending")
    session.add(ticket)
    await session.flush()
    w.event(session, flow, "dispatch_created", "system:queue", {"dispatch_id": ticket.id,
        "generation": ticket.generation, "queue": ticket.queue, "handler": ticket.handler}, task)
    return ticket


async def publish_one():
    async with db_session(fenced=False) as session:
        current = await gate(session)
        if current.configuration["paused"]:
            return False
        candidates = list(await session.scalars(select(WorkflowDispatch).where(WorkflowDispatch.state == "pending",
            WorkflowDispatch.epoch == current.epoch).order_by(WorkflowDispatch.created_at)))
        scoped = [(candidate, *(await target(session, candidate))) for candidate in candidates]
        scoped.sort(key=lambda item: item[2] == current.scheduler_state.get("last_project_id"))
        ticket = None
        for candidate, task, pid in scoped:
            if task.state != "queued":
                candidate.state = "superseded"
                continue
            if await has_capacity(session, current.configuration, pid, candidate.queue):
                ticket = candidate
                current.scheduler_state = {**current.scheduler_state, "last_project_id": pid}
                break
            candidate.error = "CAPACITY_WAIT"
        if ticket is None:
            return False
        owner = identity()
        ticket.state, ticket.publish_owner, ticket.published_at = "publishing", owner, datetime.now(UTC)
        message = {"dispatch_id": ticket.id, "generation": ticket.generation, "epoch": ticket.epoch,
                   "contract_sha256": task.contract_sha256}
        ticket_id, queue = ticket.id, ticket.queue
    error = None
    try:
        from app.delivery_celery import celery
        options = {"mandatory": True, "confirm_timeout": 5} if get_settings().delivery_broker_url else {}
        await asyncio.to_thread(celery.send_task, "tracecase.delivery.execute", kwargs=message,
                                queue=QUEUES[queue], retry=False, ignore_result=True, **options)
    except Exception:
        error = "AMQP_PUBLISH_UNAVAILABLE" if get_settings().delivery_broker_url else "REDIS_PUBLISH_UNAVAILABLE"
    async with db_session(fenced=False) as session:
        await session.execute(update(WorkflowDispatch).where(WorkflowDispatch.id == ticket_id,
            WorkflowDispatch.state == "publishing", WorkflowDispatch.publish_owner == owner).values(
                state="pending" if error else "published", error=error, publish_owner=None,
                published_at=datetime.now(UTC)).execution_options(synchronize_session=False))
    return error is None


async def admit(session, message):
    current = await gate(session)
    ticket = await session.get(WorkflowDispatch, message["dispatch_id"])
    if (ticket is None or ticket.state not in UNSTARTED or ticket.epoch != current.epoch
            or ticket.epoch != message["epoch"] or ticket.generation != message["generation"]):
        return None
    task, pid = await target(session, ticket)
    require(task.contract_sha256 == message["contract_sha256"], "DISPATCH_CONTRACT_MISMATCH")
    if task.state != "queued":
        ticket.state = "superseded"
        return None
    if not await has_capacity(session, current.configuration, pid, ticket.queue):
        ticket.state, ticket.error = "pending", "CAPACITY_WAIT"
        return None
    if ticket.service_id:
        from app import delivery_services as services
        try:
            require(ticket.handler in services.HANDLERS and ticket.handler == task.handler, "SERVICE_HANDLER_NOT_INSTALLED")
            owner = await services.claim(session, task)
        except DeliveryError as error:
            task.state, task.reason, task.revision = "blocked", str(error), task.revision + 1
            ticket.state, ticket.error = "blocked", str(error)
            services.audit(task, "blocked", reason=str(error))
            return None
        ticket.state, ticket.error = "running", None
        return ticket.id, task.id, pid, owner, {"service_handler": ticket.handler}
    flow = await session.get(WorkflowInstance, task.workflow_id)
    real = ticket.handler in {"survey.v1", "generation.v1", "verification.v1", "dag.fixture.v1", "execution.v1"}
    if real:
        from app.design_runtime import handler
        require(ticket.handler == handler(task) or ticket.handler == "dag.fixture.v1" and handler(task) == "execution.v1"
            and get_settings().delivery_queue_fixture_enabled, "DISPATCH_HANDLER_CONFLICT")
        require(ticket.handler != "generation.v1" or get_settings().delivery_generation_enabled, "DELIVERY_GENERATION_DISABLED", 423)
        if ticket.handler in {"verification.v1", "dag.fixture.v1", "execution.v1"}:
            from app.execution_runtime import validate
            await validate(session, pid, task.id)
            from app.execution_dag import can_admit
            if not await can_admit(session, task):
                ticket.state, ticket.error = "pending", "COMPETITION_OR_RESOURCE_WAIT"
                return None
    require(real or ticket.handler == "fixture.v1" and get_settings().delivery_queue_fixture_enabled,
            "REAL_AGENT_HANDLER_NOT_DELIVERED", 423)
    try:
        task, owner = await w.claim(session, flow.project_id, task.id, lease_seconds=get_settings().delivery_lease_s,
                                    queue_admitted=True)
        from app.execution_dag import admitted
        await admitted(session, task)
    except DeliveryError as error:
        ticket.state, ticket.error = "blocked", str(error)
        await w.transition(session, task, "blocked", "system:queue", flow,
                           expected=task.revision, reason=str(error))
        return None
    ticket.state, ticket.error = "running", None
    w.event(session, flow, "queue_fixture_started", "system:worker",
        {"dispatch_id": ticket.id, "worker": socket.gethostname(), "pid": os.getpid(),
         "thread": __import__("threading").current_thread().name, "queue": ticket.queue}, task)
    return ticket.id, task.id, flow.project_id, owner, {"agent_handler": ticket.handler} if real else ticket.payload


async def execute(message):
    async with db_session(fenced=False) as session:
        admission = await admit(session, message)
    if admission is None:
        return "ignored_or_waiting"
    ticket_id, sid, pid, owner, payload = admission
    try:
        if "service_handler" in payload:
            from app.delivery_services import run
            return await run(ticket_id, sid, pid, owner)
        if "agent_handler" in payload:
            from app.design_runtime import run
            return await run(ticket_id, sid, pid, owner, payload["agent_handler"])
        remaining = payload["wait_ms"] / 1000
        while remaining > 0:
            interval = min(1, remaining)
            await asyncio.sleep(interval)
            remaining -= interval
            async with db_session(fenced=False) as session:
                ticket = await session.get(WorkflowDispatch, ticket_id)
                if ticket.state == "cancelling":
                    await acknowledge_cancel(session, pid, sid, owner, ticket)
                    return "cancelled"
                await w.heartbeat(session, pid, sid, owner, lease_seconds=get_settings().delivery_lease_s)
        async with db_session(fenced=False) as session:
            await gate(session)
            ticket = await session.get(WorkflowDispatch, ticket_id)
            if ticket.state == "cancelling":
                await acknowledge_cancel(session, pid, sid, owner, ticket)
                return "cancelled"
            task, flow = await w.stage(session, pid, sid)
            output = {"rules" if task.role == "requirements" else "cases": [],
                      "questions": ["B06 无模型、无浏览器的投递验收夹具；不代表业务测试结果。"]}
            await w.finish(session, pid, sid, owner, output)
            ticket.state = "completed"
            w.event(session, flow, "queue_fixture_completed", "system:worker", {"dispatch_id": ticket_id}, task)
        return "completed"
    except Exception:
        # No automatic requeue: an owner may have disappeared after an action.
        async with db_session(fenced=False) as session:
            await session.execute(update(WorkflowDispatch).where(WorkflowDispatch.id == ticket_id,
                WorkflowDispatch.state.in_(("running", "cancelling"))).values(error="WORKER_EXECUTION_INTERRUPTED")
                .execution_options(synchronize_session=False))
        return "interrupted_wait_for_reconciliation"


async def acknowledge_cancel(session, pid, sid, owner, ticket):
    from app.execution_recovery import quarantine
    if await quarantine(session, pid, sid, owner, "CANCELLED_WITH_UNCONFIRMED_WRITE", ticket):
        return
    task, flow = await w.stage(session, pid, sid)
    await w.transition(session, task, "cancelled", "system:fixture-worker", flow, expected=task.revision,
                       owner=owner, reason="CANCELLED_BEFORE_BUSINESS_ACTIONS")
    ticket.state = "cancelled"


async def cancel(session, pid, sid, actor):
    await gate(session)
    task, flow = await w.stage(session, pid, sid)
    tickets = list(await session.scalars(select(WorkflowDispatch).where(WorkflowDispatch.stage_id == sid,
                                                                        WorkflowDispatch.state.in_(ACTIVE))))
    require(task.state in {"queued", "running"}, "STAGE_CANNOT_BE_CANCELLED_IN_CURRENT_STATE")
    if task.state == "queued":
        for ticket in tickets:
            ticket.state = "cancelled"
        await w.transition(session, task, "cancelled", actor, flow, expected=task.revision, reason="USER_CANCELLED")
    else:
        require(bool(tickets), "RUNNING_STAGE_NOT_QUEUE_MANAGED")
        for ticket in tickets:
            ticket.state = "cancelling"
        task.reason = "CANCEL_REQUESTED"
        w.event(session, flow, "cancel_requested", actor, {}, task)
    return task


async def reconcile(session):
    current = await gate(session)
    now = datetime.now(UTC)
    workflows = list(await session.scalars(select(WorkflowInstance)))
    for flow in workflows:
        await w.recover_expired(session, flow)
    from app.delivery_services import recover_expired
    await recover_expired(session)
    tickets = list(await session.scalars(select(WorkflowDispatch).where(WorkflowDispatch.state.in_(ACTIVE))))
    for ticket in tickets:
        task, _ = await target(session, ticket)
        if ticket.epoch != current.epoch:
            if ticket.state in {"running", "cancelling", "unknown"} and task.state == "needs_verification":
                ticket.state, ticket.error = "unknown", "RESTORE_EPOCH_CHANGED"
            else:
                ticket.state, ticket.error = "superseded", "RESTORE_EPOCH_CHANGED"
                latest = await session.scalar(select(func.max(WorkflowDispatch.generation)).where(target_condition(ticket)))
                if task.state == "queued" and ticket.generation == latest:
                    session.add(successor(ticket, current.epoch))
        elif task.state == "needs_verification":
            ticket.state, ticket.error = "unknown", "WORKER_LOST_DO_NOT_REPLAY"
            if not ticket.service_id:
                from app.execution_dag import finish
                await finish(session, task.id, "unknown")
        elif ticket.state in {"running", "cancelling", "unknown"}:
            if task.state in {"completed", "cancelled", "failed"}:
                from app.models import WorkflowAction
                protected = None if ticket.service_id else await session.scalar(select(WorkflowAction.id).where(
                    WorkflowAction.stage_id == task.id, WorkflowAction.protected == True).limit(1))
                if protected is None:
                    ticket.state = task.state
            elif task.state == "queued" and ticket.state == "unknown":
                ticket.state = "superseded"  # Only possible after an explicit human recovery decision.
        elif task.state != "queued":
            ticket.state = "superseded"
        elif ticket.state in {"published", "publishing"} and ticket.published_at is not None and (
                now - w.utc(ticket.published_at)).total_seconds() >= get_settings().delivery_redelivery_s:
            ticket.state = "superseded"
            session.add(successor(ticket, current.epoch))
    from app.execution_dag import schedule
    await schedule(session)
    return len(tickets)


async def rotate_epoch(session):
    current = await gate(session)
    require(current.configuration["paused"], "PAUSE_QUEUE_BEFORE_EPOCH_ROTATION")
    for task in await session.scalars(select(WorkflowStage).where(WorkflowStage.state == "running")):
        task.lease_expires_at = datetime.now(UTC)
    for job in await session.scalars(select(DeliveryServiceJob).where(DeliveryServiceJob.state == "running")):
        job.lease_expires_at = datetime.now(UTC)
    await session.flush()
    current.epoch, current.revision = identity(), current.revision + 1
    await reconcile(session)
    return current


async def status(session, pid):
    current = await session.get(WorkflowQueueGate, 1)
    tickets = list(await session.scalars(select(WorkflowDispatch).outerjoin(WorkflowStage,
        WorkflowStage.id == WorkflowDispatch.stage_id).outerjoin(WorkflowInstance, WorkflowInstance.id == WorkflowStage.workflow_id)
        .outerjoin(DeliveryServiceJob, DeliveryServiceJob.id == WorkflowDispatch.service_id)
        .where(func.coalesce(WorkflowInstance.project_id, DeliveryServiceJob.project_id) == pid).order_by(WorkflowDispatch.created_at.desc())))
    cfg = limits(current.configuration if current else initial_configuration())
    active = list(await session.scalars(select(WorkflowDispatch).where(WorkflowDispatch.state.in_(("running", "cancelling", "unknown")))))
    browser_used = sum(t.queue == "browser" for t in active)
    from app.models import WorkflowModelCall
    model_used = await session.scalar(select(func.count()).select_from(WorkflowModelCall).where(WorkflowModelCall.state == "reserved"))
    return {"enabled": get_settings().enable_delivery_queue, "fixture_enabled": get_settings().delivery_queue_fixture_enabled,
        "resources": {"global_used": len(active), "browser_used": browser_used, "model_used": model_used,
            "unknown_owners": sum(t.state == "unknown" for t in active),
            "browser_admission_limit": min(cfg["browser_limit"], max(0, cfg["global_limit"] - 1)),
            "draining": len(active) > cfg["global_limit"] or browser_used > cfg["browser_limit"]},
        "configuration": limits(current.configuration if current else initial_configuration()), "revision": current.revision if current else 0,
        "items": [{"id": t.id, "stage_id": t.stage_id, "service_id": t.service_id, "generation": t.generation, "state": t.state,
                   "queue": t.queue, "handler": t.handler, "error": t.error} for t in tickets]}


class Publisher:
    def __init__(self):
        self.task = None

    async def start(self):
        await initialize()
        self.task = asyncio.create_task(self.loop())

    async def stop(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    async def loop(self):
        while True:
            try:
                async with db_session(fenced=False) as session:
                    await reconcile(session)
                for _ in range(20):
                    if not await publish_one():
                        break
            except Exception:
                log.warning("Delivery reconciliation unavailable; durable dispatches retained")
            await asyncio.sleep(1)
