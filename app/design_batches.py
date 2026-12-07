"""Persistent bounded design batches built from existing workflow stages."""
from pydantic import Field
from sqlalchemy import select

from app import product_assets as a, workflows as w
from app.agent_contracts import Limits
from app.models import WorkflowEvent, WorkflowStage


class BatchInput(a.Input):
    name: str = Field(min_length=1, max_length=300)
    input_versions: list[str] = Field(min_length=1, max_length=100)
    environment_id: int
    target_role: str = Field(min_length=1, max_length=60)
    observation_ids: list[str] = Field(default_factory=list, max_length=30)
    limits: Limits
    request_key: str = Field(min_length=8, max_length=100)


class RevisionInput(a.Input):
    source_stage_id: str
    input_versions: list[str] = Field(min_length=1, max_length=100)
    observation_ids: list[str] = Field(default_factory=list, max_length=30)
    reason: str = Field(min_length=1, max_length=2000)
    request_key: str = Field(min_length=8, max_length=100)


async def revise(session, pid, bid, body, actor):
    from app.models import WorkflowBudget
    await w.lock_project(session, pid)
    batch = await detail(session, pid, bid)
    a.require(body.source_stage_id in {item["stage_id"] for item in batch["items"]}, "BATCH_SOURCE_STAGE_OUTSIDE_SCOPE", 403)
    source, flow = await w.stage(session, pid, body.source_stage_id)
    envelope = w.envelope_for(source)
    a.require(source.state in {"completed", "blocked", "failed", "cancelled", "waiting_human"}, "BATCH_SOURCE_NOT_SETTLED")
    refs = await w.references(session, pid, body.input_versions, current=True)
    a.require(len(set(body.input_versions)) == len(body.input_versions)
        and {asset.id for _, asset in refs} <= {ref.asset_id for ref in envelope.input_versions}, "BATCH_REVISION_OUTSIDE_SOURCE_SCOPE", 403)
    fingerprint = a.digest(body.model_dump(mode="json"))
    # Event JSON is inspected under the project lock; retries never create a second child.
    for event in await session.scalars(select(WorkflowEvent).where(WorkflowEvent.workflow_id == bid,
            WorkflowEvent.event == "design_batch_revised")):
        if event.data["request_key"] == body.request_key:
            a.require(event.data["input_sha256"] == fingerprint, "IDEMPOTENCY_KEY_REUSED")
            return await detail(session, pid, bid)
    budget = await session.get(WorkflowBudget, bid)
    limits = Limits.model_validate(budget.limits)
    a.require(budget.calls < limits.max_calls and budget.tokens + budget.reserved < limits.max_tokens,
        "MODEL_SHARED_BUDGET_EXHAUSTED")
    a.require(len(batch["items"]) < 100, "BATCH_STAGE_LIMIT_EXHAUSTED")
    child, _ = await w.add_stage(session, flow, w.StageInput(role="design", mode="design", input_versions=body.input_versions,
        environment_id=envelope.environment_id, target_role=envelope.target_role, observation_ids=body.observation_ids,
        limits=limits.model_copy(update={"max_calls": 1}), request_key="batch-revision:" + a.digest({"batch": bid, "key": body.request_key})), actor)
    w.event(session, flow, "design_batch_revised", actor, {"request_key": body.request_key, "input_sha256": fingerprint,
        "source_stage_id": source.id, "stage_id": child.id, "reason": body.reason, "candidate_approval": False})
    await session.flush()
    return await detail(session, pid, bid)


async def create(session, pid, body, actor):
    a.require(len(body.input_versions) == len(set(body.input_versions)), "DUPLICATE_VERSION_REFERENCE", 422)
    a.require(body.limits.max_calls >= len(body.input_versions), "BATCH_CALL_BUDGET_TOO_SMALL", 422)
    flow, reused = await w.create(session, pid, w.WorkflowInput(
        name=body.name, input_versions=body.input_versions, limits=body.limits, request_key=body.request_key), actor)
    marker = await session.scalar(select(WorkflowEvent).where(WorkflowEvent.workflow_id == flow.id,
        WorkflowEvent.event == "design_batch_created"))
    fingerprint = a.digest(body.model_dump(mode="json"))
    if reused:
        a.require(marker is not None and marker.data["input_sha256"] == fingerprint, "IDEMPOTENCY_KEY_REUSED")
        return await detail(session, pid, flow.id)
    stage_ids = []
    for index, vid in enumerate(body.input_versions):
        task, _ = await w.add_stage(session, flow, w.StageInput(role="design", mode="design", input_versions=[vid],
            environment_id=body.environment_id, target_role=body.target_role, observation_ids=body.observation_ids,
            limits=body.limits.model_copy(update={"max_calls": 1}),
            request_key="design-batch:" + a.digest({"batch": flow.id, "index": index})), actor)
        stage_ids.append(task.id)
    w.event(session, flow, "design_batch_created", actor,
        {"input_sha256": fingerprint, "stage_ids": stage_ids, "candidate_approval": False})
    await session.flush()
    return await detail(session, pid, flow.id)


async def detail(session, pid, bid):
    flow = await w.instance(session, pid, bid)
    marker = await session.scalar(select(WorkflowEvent).where(WorkflowEvent.workflow_id == flow.id,
        WorkflowEvent.event == "design_batch_created"))
    a.require(marker is not None, "DESIGN_BATCH_NOT_FOUND", 404)
    tasks = {t.id: t for t in await session.scalars(select(WorkflowStage).where(WorkflowStage.workflow_id == flow.id))}
    revised = list(await session.scalars(select(WorkflowEvent).where(WorkflowEvent.workflow_id == flow.id,
        WorkflowEvent.event == "design_batch_revised").order_by(WorkflowEvent.created_at, WorkflowEvent.id)))
    stage_ids = marker.data["stage_ids"] + [event.data["stage_id"] for event in revised]
    return {"id": flow.id, "name": flow.name, "candidate_approval": False,
        "items": [{"stage_id": sid, "state": tasks[sid].state, "reason": tasks[sid].reason,
            "input_asset_ids": [r["asset_id"] for r in tasks[sid].contract["input_versions"]],
            "input_versions": [r["version_id"] for r in tasks[sid].contract["input_versions"]]}
            for sid in stage_ids]}


async def dispatch(session, pid, bid, actor):
    from app.design_runtime import enqueue
    from app.models import WorkflowDispatch
    await w.lock_project(session, pid)
    result = await detail(session, pid, bid)
    dispatched = []
    for item in result["items"]:
        if item["state"] != "queued":
            continue
        prior = await session.scalar(select(WorkflowDispatch).where(WorkflowDispatch.stage_id == item["stage_id"]))
        if prior is not None:
            continue
        ticket = await enqueue(session, pid, item["stage_id"])
        dispatched.append(ticket.stage_id)
    flow = await w.instance(session, pid, bid)
    w.event(session, flow, "design_batch_dispatched", actor, {"stage_ids": dispatched})
    return {**result, "dispatched": dispatched}
