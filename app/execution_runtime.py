"""Durable execution-role coordination. Evidence is collected by trusted code only."""
from datetime import UTC, datetime

from pydantic import Field
from sqlalchemy import select

from app import product_assets as a, workflows as w, execution_admission as gate
from app.agent_contracts import Limits
from app.db import db_session
from app.models import WorkflowStage, ExecutionEvidence, WorkflowTodo, PlanCheck
from app.delivery_verification import Evidence, Scope, evaluate


class VerifyInput(a.Input):
    case_version_id: str
    target_id: str
    object_id: str = Field(min_length=1, max_length=100)
    namespace: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    evidence_ids: list[str] = Field(default_factory=list, max_length=500)
    request_key: str = Field(min_length=8, max_length=100)


async def get_work(session, stage_id):
    stage = await session.get(WorkflowStage, stage_id)
    return stage if stage is not None and stage.work_plan_id is not None else None


async def create(session, pid, plan_id, body, actor, *, mode="verify", extra=None):
    from app import execution_targets as targets
    await a.lock_scope(session, pid)
    plan = await gate.load(session, pid, plan_id)
    target_row, _, target = await targets.load(session, pid, body.target_id)
    a.require(target_row.environment_id == plan.payload["environment"]["id"], "TARGET_PLAN_ENVIRONMENT_MISMATCH")
    selected = [c for c in plan.payload["cases"] if c["version_id"] == body.case_version_id]
    a.require(len(selected) == 1, "VERIFICATION_CASE_NOT_IN_PLAN")
    case = w_case(selected[0]["semantics"])
    await targets.authorize_case(session, pid, target, body.case_version_id, case.target_role)
    limits = Limits.model_validate(plan.payload["limits"])
    a.require(limits.deadline > datetime.now(UTC), "PLAN_DEADLINE_EXCEEDED")
    errors = await gate.reasons(session, pid, plan.payload["versions"], historical=plan.payload["historical"])
    a.require(not errors, "EXECUTION_BASIS_NOT_CURRENT_AND_APPROVED")
    if mode == "execute" and not (extra or {}).get("fixture"):
        a.require(not await gate.current_reasons(session, pid, plan.payload), "EXECUTION_PLAN_NOT_ADMISSIBLE")
    descriptor = {"mode": mode, "target_id": target_row.id, "target_revision": target_row.revision,
        "target_configuration_sha256": a.digest(target_row.configuration), "object_id": body.object_id,
        "namespace": body.namespace, "evidence_ids": body.evidence_ids, **(extra or {}), "technical_only": target["technical_only"]}
    if extra and extra.get("workflow_id"):
        flow = await w.instance(session, pid, extra["workflow_id"])
        a.require(body.case_version_id in flow.input_versions, "EXECUTION_CASE_OUTSIDE_WORKFLOW")
    else:
        flow, _ = await w.create(session, pid, w.WorkflowInput(name="Technical execution / " + mode,
            input_versions=[body.case_version_id], limits=limits, request_key="flow:" + body.request_key), actor)
    stage, duplicate = await w.add_stage(session, flow, w.StageInput(role="verification" if mode == "verify" else "operation",
        mode=mode, input_versions=[body.case_version_id], limits=limits, request_key="stage:" + body.request_key,
        environment_id=target_row.environment_id, target_role=case.target_role,
        authentication=case.authentication), actor)
    old = await get_work(session, stage.id)
    fingerprint = a.digest(descriptor)
    if old:
        a.require(old.work_plan_id == plan.id and old.work_sha256 == fingerprint, "IDEMPOTENCY_KEY_REUSED")
        return old
    a.require(not duplicate, "EXECUTION_WORK_DESCRIPTOR_MISSING")
    stage.work_project_id = pid
    stage.work_plan_id = plan.id
    stage.work_case_version_id = body.case_version_id
    stage.work_descriptor = descriptor
    stage.work_sha256 = fingerprint
    stage.work_created_at = datetime.now(UTC)
    stage.contract = {**stage.contract, "execution_work_id": stage.id,
        "actions": [item.model_dump() for item in case.actions] if mode == "execute" else []}
    if mode == "execute":
        w.contracts.install_execution()
        stage.contract = {**stage.contract, "capabilities": [w.contracts.TOOLS["browser.command"].reference.model_dump()]}
    stage.contract_sha256 = a.digest(stage.contract)
    stage.state, stage.reason = "queued", None
    await session.flush()
    return stage


def w_case(value):
    from app.test_design import FunctionalCase
    return FunctionalCase.model_validate(value)


async def validate(session, pid, sid, *, capability_kinds=None):
    from app import execution_targets as targets
    work = await get_work(session, sid)
    a.require(work is not None and work.work_project_id == pid and a.digest(work.work_descriptor) == work.work_sha256,
        "EXECUTION_WORK_CHANGED_OR_OUTSIDE_PROJECT")
    task, flow = await w.stage(session, pid, sid)
    a.require(task.contract.get("execution_work_id") == sid, "EXECUTION_WORK_NOT_BOUND_TO_TASK")
    await w.validate_inputs(session, task, pid)
    plan = await gate.load(session, pid, work.work_plan_id)
    target_row, adapter, target = await targets.load(session, pid, work.work_descriptor["target_id"])
    a.require(target_row.environment_id == plan.payload["environment"]["id"]
        and target_row.revision == work.work_descriptor["target_revision"]
        and a.digest(target_row.configuration) == work.work_descriptor["target_configuration_sha256"], "TARGET_CONFIGURATION_DRIFT")
    await targets.refresh(session, target_row.environment_id)
    a.require(target["build_id"] == plan.payload["declared_build"], "TARGET_BUILD_MISMATCH")
    errors = await gate.reasons(session, pid, plan.payload["versions"], historical=plan.payload["historical"])
    a.require(not errors, "EXECUTION_BASIS_NOT_CURRENT_AND_APPROVED")
    a.require(plan.payload["runtime"] == gate.runtime_identity(), "EXECUTION_RUNTIME_CHANGED")
    from app.workflow_context import model_identity
    a.require(await model_identity() == plan.payload["model"], "MODEL_CONFIGURATION_CHANGED")
    a.require(Limits.model_validate(plan.payload["limits"]).deadline > datetime.now(UTC), "PLAN_DEADLINE_EXCEEDED")
    kinds = capability_kinds or ({"execution", "verification", "assertion", "evidence", "build"}
        if work.work_descriptor["mode"] == "execute" and not work.work_descriptor.get("fixture")
        else {"verification", "assertion", "evidence", "build"})
    for kind in kinds:
        name = f"target.{target_row.id}.{kind}"
        expected = next((c for c in plan.payload["capabilities"] if c["kind"] == kind and c["name"] == name), None)
        installed = gate.CAPABILITIES.get((kind, name, "1"))
        a.require(expected is not None and installed is not None and {**installed.snapshot(), "installed": True} == expected,
            "FROZEN_CAPABILITY_CHANGED_OR_MISSING")
    selected = next(c for c in plan.payload["cases"] if c["version_id"] == work.work_case_version_id)
    await targets.authorize_case(session, pid, target, work.work_case_version_id, w_case(selected["semantics"]).target_role)
    return work, task, flow, plan, w_case(selected["semantics"]), adapter, target


async def persist(session, pid, sid, owner, evidence):
    task, flow = await w.stage(session, pid, sid)
    w.owned(task, owner)
    a.require(evidence.scope.task_id == sid and evidence.scope.attempt == task.attempt,
        "EVIDENCE_OUTSIDE_CURRENT_ATTEMPT")
    payload = evidence.model_dump(mode="json")
    old = await session.get(ExecutionEvidence, evidence.id)
    if old:
        a.require(old.project_id == pid and old.payload == payload, "EVIDENCE_ID_REUSED")
        return old
    row = ExecutionEvidence(id=evidence.id, project_id=pid, stage_id=sid, payload=payload, sha256=a.digest(payload))
    session.add(row)
    w.event(session, flow, "trusted_observation", "system:collector", {"attempt": task.attempt,
        "evidence_id": row.id, "source": evidence.source, "phase": evidence.phase}, task)
    await session.flush()
    return row


async def records(session, pid, ids):
    values = []
    for eid in ids:
        row = await session.get(ExecutionEvidence, eid)
        a.require(row is not None and row.project_id == pid and row.sha256 == a.digest(row.payload),
            "EVIDENCE_NOT_AVAILABLE_IN_PROJECT", 403)
        values.append(Evidence.model_validate(row.payload))
    return values


async def report(session, pid, sid, owner, scope, case, evidence, *, request_key):
    task, flow = await w.stage(session, pid, sid)
    w.owned(task, owner)
    work = await get_work(session, sid)
    fingerprint = a.digest({"scope": scope.model_dump(), "evidence": [e.model_dump(mode="json") for e in evidence]})
    prior = list(await session.scalars(select(PlanCheck).where(PlanCheck.plan_id == work.work_plan_id)))
    for old in prior:
        if old.payload.get("verification_request_key") == request_key:
            a.require(old.payload["fingerprint"] == fingerprint, "IDEMPOTENCY_KEY_REUSED")
            return old.payload["report"]
    result = evaluate(case, scope, evidence)
    payload = {"phase": "verification", "verification_request_key": request_key, "fingerprint": fingerprint,
        "report": result, "evidence_ids": [e.id for e in evidence], "verifier_stage_id": sid,
        "technical_only": work.work_descriptor["technical_only"], "execution_enabled": work.work_descriptor["mode"] == "execute"}
    check = PlanCheck(id=a.identity(), plan_id=work.work_plan_id, payload=payload, sha256=a.digest(payload))
    session.add(check)
    if result["status"] == "insufficient_evidence":
        session.add(WorkflowTodo(id=a.identity(), stage_id=sid, kind="evidence", state="open", revision=1,
            question=result["reason"] + ": " + ", ".join(result["missing_evidence"]),
            input_versions=task.contract["input_versions"], impact_versions=[work.work_case_version_id],
            candidates=[check.id], request_key="evidence:" + check.id, request_sha256=fingerprint))
    work.work_result = {"check_id": check.id, **result}
    w.event(session, flow, "verification_recorded", "system:verification", {"check_id": check.id, "report": result}, task)
    await session.flush()
    return result


async def verify(pid, sid, owner):
    async with db_session(fenced=False) as session:
        work, task, _, plan, case, adapter, target = await validate(session, pid, sid)
        w.owned(task, owner)
        evidence = await records(session, pid, work.work_descriptor["evidence_ids"])
        if evidence:
            scope = evidence[0].scope
            a.require(scope.plan_id == plan.id and scope.case_version_id == work.work_case_version_id
                and scope.object_id == work.work_descriptor["object_id"] and scope.build_id == target["build_id"]
                and scope.data_generation == target["data_generation"], "EVIDENCE_SCOPE_MISMATCH")
        else:
            scope = Scope(plan_id=plan.id, case_version_id=work.work_case_version_id, task_id=sid, attempt=task.attempt,
                object_id=work.work_descriptor["object_id"], build_id=target["build_id"], data_generation=target["data_generation"])
    # Verification of existing captures never reopens or reruns the browser.
    async with db_session(fenced=False) as session:
        work, task, flow, _, case, _, _ = await validate(session, pid, sid)
        result = await report(session, pid, sid, owner, scope, case, evidence, request_key=f"verify:{sid}:{task.attempt}")
        state = "waiting_human" if result["status"] == "insufficient_evidence" else "completed"
        await w.transition(session, task, state, "system:verification", flow, expected=task.revision,
            owner=owner, reason=result["reason"], output={"kind": "verification", "content": result, "formal_approval": False})
    return result


class EvidenceNote(a.Input):
    expected_revision: int = Field(ge=1)
    note: str = Field(min_length=1, max_length=4000)
    evidence_ids: list[str] = Field(default_factory=list, max_length=100)
    decision: str = Field(pattern=r"^(record|abandon)$")
    request_key: str = Field(min_length=8, max_length=100)


async def answer(session, pid, tid, body, actor):
    from sqlalchemy import update
    await a.lock_scope(session, pid)
    todo = await session.get(WorkflowTodo, tid)
    a.require(todo is not None, "TODO_NOT_FOUND", 404)
    task, flow = await w.stage(session, pid, todo.stage_id)
    a.require(todo.kind == "evidence", "TODO_NOT_EVIDENCE")
    fingerprint = a.digest({"body": body.model_dump(), "actor": actor})
    if todo.answer:
        a.require(todo.answer.get("fingerprint") == fingerprint, "TODO_ALREADY_DECIDED")
        return todo
    await records(session, pid, body.evidence_ids)
    answer = {**body.model_dump(), "actor": actor, "fingerprint": fingerprint,
        "recorded_at": datetime.now(UTC).isoformat(), "changes_verdict": False}
    changed = await session.execute(update(WorkflowTodo).where(WorkflowTodo.id == tid,
        WorkflowTodo.revision == body.expected_revision, WorkflowTodo.state == "open").values(
            state="decided", revision=todo.revision + 1, answer=answer).execution_options(synchronize_session=False))
    a.require(changed.rowcount == 1, "TODO_REVISION_CONFLICT")
    w.event(session, flow, "evidence_human_note", actor, {"todo_id": tid, "answer": answer}, task)
    if task.state == "waiting_human":
        await w.transition(session, task, "cancelled" if body.decision == "abandon" else "blocked", actor, flow,
            expected=task.revision, reason="HUMAN_EVIDENCE_NOTE_RECORDED")
    await session.refresh(todo)
    return todo
