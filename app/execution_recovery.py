"""Read-only recovery observations; later facts never replace original-time evidence."""
from datetime import UTC, datetime

import psutil
from pydantic import Field
from sqlalchemy import select

from app import product_assets as a, workflows as w, execution_runtime as runtime, workflow_queue as q
from app.db import db_session
from app.delivery_verification import Scope, capture
from app.models import WorkflowStage, ExecutionBinding, WorkflowAction, WorkflowEvent, WorkflowTodo


async def quarantine(session, pid, sid, owner, reason, ticket):
    work = await runtime.get_work(session, sid)
    if work is None:
        return False
    actions = list(await session.scalars(select(WorkflowAction).where(WorkflowAction.stage_id == sid,
        WorkflowAction.protected == True)))
    if not actions:
        return False
    task, flow = await w.stage(session, pid, sid)
    w.owned(task, owner)
    for action in actions:
        action.state, action.revision = "unknown", action.revision + 1
    await w.transition(session, task, "needs_verification", "system:recovery", flow,
        expected=task.revision, owner=owner, reason=reason)
    ticket.state, ticket.error = "unknown", reason
    todo = await session.scalar(select(WorkflowTodo).where(WorkflowTodo.stage_id == sid,
        WorkflowTodo.kind == "recovery", WorkflowTodo.state == "open"))
    if todo is None:
        session.add(WorkflowTodo(id=a.identity(), stage_id=sid, kind="recovery", state="open", revision=1,
            question="写入结果不明：确认浏览器停止，核对业务审计及对象状态后人工处置；禁止重放。",
            input_versions=task.contract["input_versions"], impact_versions=[work.work_case_version_id], candidates=[],
            request_key=f"recovery:{sid}:{task.attempt}", request_sha256=a.digest({"stage": sid, "attempt": task.attempt})))
    binding = await session.get(ExecutionBinding, work.work_descriptor.get("binding_id"))
    if binding:
        binding.state, binding.evidence_sealed = "needs_verification", False
    from app.execution_dag import finish
    await finish(session, sid, "unknown")
    return True


async def require_stopped(session, task):
    events = list(await session.scalars(select(WorkflowEvent).where(WorkflowEvent.stage_id == task.id,
        WorkflowEvent.event == "browser_process_started")))
    for event in events:
        data = event.data
        try:
            process = psutil.Process(data["pid"])
            alive = abs(process.create_time() - data["start_time"]) < .01 and process.status() != psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            alive = False
        a.require(not alive, "ORIGINAL_BROWSER_PROCESS_STILL_RUNNING")
    a.require(task.owner is None, "ORIGINAL_WORKER_NOT_RELEASED")


async def validate_resolution(session, pid, task, action, body):
    await require_stopped(session, task)
    if body.decision == "abandon":
        return
    work = await runtime.get_work(session, task.id)
    evidence = await runtime.records(session, pid, body.evidence_refs)
    a.require(bool(evidence) and all(e.scope.task_id == task.id and e.scope.attempt == action.attempt
        and e.scope.object_id == work.work_descriptor["object_id"] and e.source == "business"
        and e.phase == "supplement" and e.content.get("origin_stage_id") == task.id for e in evidence),
        "RECOVERY_EVIDENCE_NOT_BOUND_TO_ORIGINAL_ACTION")
    # Human interpretation remains explicit; observations include audit records and collection time.


async def prepare_resume(session, pid, task, evidence_ids, actor):
    """Only an explicit, evidenced nonperformance decision permits another attempt."""
    from datetime import timedelta
    from app.models import ExecutionNode, ExecutionFlow, WorkflowDispatch
    from app.execution_preparation import check_initial, history
    from app.test_design import Flow
    await require_stopped(session, task)
    from app.pi_operation_recovery import prior_context
    await prior_context(session, task)
    work, _, flow, _, case, adapter, target = await runtime.validate(session, pid, task.id)
    if work.work_descriptor.get("node_id"):
        node = await session.get(ExecutionNode, work.work_descriptor["node_id"])
        graph_row = await session.get(ExecutionFlow, node.flow_id)
        graph = Flow.model_validate(graph_row.work_descriptor["graph"])
        a.require(not any(node.key in g.participants for g in graph.competition_groups), "COMPETITION_REQUIRES_NEW_FULL_GROUP")
    evidence = await runtime.records(session, pid, evidence_ids)
    a.require(evidence and all(e.scope.task_id == task.id and e.scope.object_id == work.work_descriptor["object_id"]
        and e.phase == "supplement" and e.source == "business" for e in evidence), "RECOVERY_EVIDENCE_NOT_BOUND_TO_ORIGINAL_ACTION")
    actions = list(await session.scalars(select(WorkflowAction).where(WorkflowAction.stage_id == task.id)))
    a.require(all(not action.protected for action in actions), "UNKNOWN_ACTION_STILL_PROTECTED")
    if any(action.state != "verified_not_performed" for action in actions):
        return "ORIGINAL_ACTION_ALREADY_PERFORMED_READ_ONLY_REVIEW_REQUIRED"
    a.require(case.authentication.expected_transition == "none", "AUTHENTICATION_INITIAL_STATE_CANNOT_BE_RECREATED")
    actual = await adapter.build(target)
    a.require(actual.get("build_id") == target["build_id"] and actual.get("data_generation") == target["data_generation"], "ACTUAL_TARGET_DRIFT")
    facts = await adapter.facts(target, work.work_descriptor["object_id"], work.work_descriptor["namespace"])
    check_initial(case, facts, adapter)
    binding = await session.get(ExecutionBinding, work.work_descriptor.get("binding_id"))
    if binding:
        binding.state = "ready"
        history(binding, "explicit_nonperformance_resume", stage_id=task.id, actor=actor, evidence_ids=evidence_ids)
    if work.work_descriptor.get("node_id"):
        node.outputs = {**node.outputs, "prior_started_at": node.started_at.isoformat() if node.started_at else None}
        node.state, node.started_at = "reserved", None
        node.reserved_until = datetime.now(UTC) + timedelta(seconds=30)
    for ticket in await session.scalars(select(WorkflowDispatch).where(WorkflowDispatch.stage_id == task.id,
        WorkflowDispatch.state == "unknown")):
        ticket.state = "superseded"
    w.event(session, flow, "explicit_nonperformance_resume_authorized", actor, {"evidence_ids": evidence_ids}, task)
    return None


class SupplementInput(a.Input):
    gap: str = Field(min_length=1, max_length=1000)
    request_key: str = Field(min_length=8, max_length=100)


async def create(session, pid, sid, body, actor):
    await q.gate(session)
    work, task, flow, _, _, _, _ = await runtime.validate(session, pid, sid)
    a.require(work.work_descriptor["mode"] == "execute" and task.state in {"needs_verification", "waiting_human", "blocked", "completed"},
        "ORIGINAL_EXECUTION_NOT_SETTLED")
    await require_stopped(session, task)
    prior = list(await session.scalars(select(WorkflowStage).where(WorkflowStage.work_project_id == pid)))
    duplicates = [r for r in prior if r.work_descriptor.get("origin_stage_id") == sid]
    key = "supplement:" + body.request_key
    existing = next((r for r in duplicates if r.work_descriptor.get("supplement_request_key") == key), None)
    if existing:
        a.require(existing.work_descriptor["gap"] == body.gap, "IDEMPOTENCY_KEY_REUSED")
        return existing
    a.require(len(duplicates) < 3, "SUPPLEMENT_COUNT_EXHAUSTED")
    return await runtime.create(session, pid, work.work_plan_id, runtime.VerifyInput(case_version_id=work.work_case_version_id,
        target_id=work.work_descriptor["target_id"], object_id=work.work_descriptor["object_id"], namespace=work.work_descriptor["namespace"],
        request_key=key), actor, extra={"workflow_id": flow.id, "origin_stage_id": sid,
            "origin_attempt": task.attempt, "gap": body.gap, "supplement_request_key": key})


async def observe(pid, sid, owner):
    async with db_session(fenced=False) as session:
        work, task, _, plan, case, adapter, target = await runtime.validate(session, pid, sid)
        w.owned(task, owner)
        descriptor = dict(work.work_descriptor)
        origin, _ = await w.stage(session, pid, descriptor["origin_stage_id"])
        await require_stopped(session, origin)
    from app.execution_operation import step
    await step(pid, sid, owner, "read_only_supplement")
    actual = await adapter.build(target)
    a.require(actual.get("build_id") == target["build_id"] and actual.get("data_generation") == target["data_generation"], "ACTUAL_TARGET_DRIFT")
    facts = await adapter.facts(target, descriptor["object_id"], descriptor["namespace"])
    scope = Scope(plan_id=plan.id, case_version_id=work.work_case_version_id, task_id=descriptor["origin_stage_id"],
        attempt=descriptor["origin_attempt"], object_id=descriptor["object_id"], build_id=target["build_id"], data_generation=target["data_generation"])
    evidence = capture(scope, case, source="business", phase="supplement", sequence=0, labels=[],
        content={"origin_stage_id": descriptor["origin_stage_id"], "observer_stage_id": sid, "gap": descriptor["gap"],
            "facts": facts, "collected_at": datetime.now(UTC).isoformat(), "original_time_proof": False})
    async with db_session(fenced=False) as session:
        await q.gate(session)
        work, task, flow, *_ = await runtime.validate(session, pid, sid)
        w.owned(task, owner)
        from app.models import ExecutionEvidence
        payload = evidence.model_dump(mode="json")
        session.add(ExecutionEvidence(id=evidence.id, project_id=pid, stage_id=sid, payload=payload, sha256=a.digest(payload)))
        work.work_result = {"evidence_id": evidence.id, "origin_stage_id": descriptor["origin_stage_id"],
            "changes_verdict": False, "original_time_proof": False}
        await w.transition(session, task, "completed", "system:read-only-observer", flow, expected=task.revision,
            owner=owner, output={"kind": "supplement", "content": work.work_result, "formal_approval": False})
        return work.work_result
