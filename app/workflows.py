"""B02/B03: durable stages, human waits, ownership and unknown-write isolation."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from pydantic import Field, ValidationError
from sqlalchemy import func, select, update

from app import agent_contracts as contracts
from app import report_preferences
from app.models import (Environment, Project, WorkflowAction, WorkflowEvent,
                        WorkflowInstance, WorkflowStage, WorkflowTodo)
from app.product_assets import (Input, dependencies, digest, identity, latest_review, references,
                                require, version)


class WorkflowInput(Input):
    name: str = Field(min_length=1, max_length=300)
    input_versions: list[str] = Field(min_length=1, max_length=200)
    request_key: str = Field(min_length=8, max_length=100)
    limits: contracts.Limits | None = None


class StageInput(Input):
    role: contracts.Role
    mode: contracts.Mode
    input_versions: list[str] = Field(min_length=1, max_length=200)
    environment_id: int | None = None
    report_language: report_preferences.Language | None = None
    target_role: str | None = None
    authentication: contracts.AuthenticationPolicy | None = None
    survey_grant_id: str | None = None
    observation_ids: list[str] = Field(default_factory=list, max_length=30)
    limits: contracts.Limits
    request_key: str = Field(min_length=8, max_length=100)


class ClarificationInput(contracts.ClarificationRequest):
    expected_revision: int = Field(ge=1)


class AnswerInput(Input):
    expected_revision: int = Field(ge=1)
    expected_stage_revision: int = Field(ge=1)
    answer: str = Field(min_length=1, max_length=8000)
    request_key: str = Field(min_length=8, max_length=100)


class RecoveryInput(Input):
    expected_revision: int = Field(ge=1)
    decision: str = Field(pattern=r"^(resume|abandon)$")
    evidence_refs: list[str] = Field(min_length=1, max_length=100)


class ActionResolution(Input):
    expected_revision: int = Field(ge=1)
    decision: str = Field(pattern=r"^(performed|not_performed|abandon)$")
    evidence_refs: list[str] = Field(default_factory=list, max_length=100)


def utc(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


async def instance(session, pid, wid):
    row = await session.scalar(select(WorkflowInstance).where(WorkflowInstance.id == wid, WorkflowInstance.project_id == pid))
    require(row is not None, "WORKFLOW_NOT_FOUND_IN_PROJECT", 404)
    return row


def runtime_block_reason(task):
    if task.role == "operation":
        envelope = envelope_for(task)
        if envelope.execution_work_id == task.id and task.mode == "execute":
            return None
        return None if task.mode == "survey" and envelope.survey_grant_id else "BROWSER_CAPABILITY_NOT_DELIVERED"
    if task.role == "verification" and envelope_for(task).execution_work_id == task.id:
        return None
    return "BUSINESS_VERIFIER_NOT_DELIVERED" if task.role == "verification" else None


async def stage(session, pid, sid):
    row = (await session.execute(select(WorkflowStage, WorkflowInstance)
        .join(WorkflowInstance, WorkflowInstance.id == WorkflowStage.workflow_id)
        .where(WorkflowStage.id == sid, WorkflowInstance.project_id == pid))).first()
    require(row is not None, "STAGE_NOT_FOUND_IN_PROJECT", 404)
    return row


def event(session, workflow, name, actor, data, task=None):
    row = WorkflowEvent(id=identity(), workflow_id=workflow.id, stage_id=task.id if task else None,
                        event=name, actor=actor, data=data)
    session.add(row)
    return row


async def lock_project(session, pid):
    changed = await session.execute(update(Project).where(Project.id == pid).values(id=Project.id))
    require(changed.rowcount == 1, "PROJECT_NOT_FOUND", 404)


async def create(session, pid, body, actor):
    await lock_project(session, pid)
    fingerprint = digest({"pid": pid, "body": body.model_dump(mode="json"), "actor": actor})
    prior = await session.scalar(select(WorkflowInstance).where(WorkflowInstance.request_key == body.request_key))
    if prior:
        require(prior.request_sha256 == fingerprint, "IDEMPOTENCY_KEY_REUSED")
        return prior, True
    await references(session, pid, body.input_versions, current=True)
    row = WorkflowInstance(id=identity(), project_id=pid, name=body.name, input_versions=body.input_versions,
                           created_by=actor, request_key=body.request_key, request_sha256=fingerprint)
    session.add(row)
    await session.flush()
    from app import workflow_budget
    await workflow_budget.initialize(session, row, body.limits or workflow_budget.defaults())
    event(session, row, "workflow_created", actor, {"input_versions": body.input_versions})
    return row, False


async def add_stage(session, workflow, body, actor):
    await lock_project(session, workflow.project_id)
    fields = body.model_dump(mode="json")
    if "report_language" not in body.model_fields_set:
        fields.pop("report_language")
    fingerprint = digest({"workflow": workflow.id, "body": fields, "actor": actor})
    prior = await session.scalar(select(WorkflowStage).where(WorkflowStage.request_key == body.request_key))
    if prior:
        require(prior.request_sha256 == fingerprint, "IDEMPOTENCY_KEY_REUSED")
        return prior, True
    refs = await references(session, workflow.project_id, body.input_versions, current=True)
    if body.environment_id is not None:
        environment = await session.get(Environment, body.environment_id)
        require(environment is not None and environment.project_id == workflow.project_id, "ENVIRONMENT_OUTSIDE_PROJECT", 403)
    if body.target_role is not None:
        project = await session.get(Project, workflow.project_id)
        require(body.target_role in project.roles, "TARGET_ROLE_NOT_CONFIGURED", 422)
    if body.role == "requirements":
        require(all(asset.kind == "source" for _, asset in refs), "ANALYST_REQUIRES_SOURCE_VERSIONS", 422)
    if body.role == "design":
        require(all(asset.kind == "rule" for _, asset in refs), "DESIGN_REQUIRES_RULE_VERSIONS", 422)
        for value, _ in refs:
            approval = await latest_review(session, value.id)
            require(approval is not None and approval.decision == "approved", "DESIGN_RULE_NOT_CONFIRMED")
    sid = identity()
    try:
        envelope = contracts.Envelope(project_id=workflow.project_id, workflow_id=workflow.id, stage_id=sid,
            role=body.role, mode=body.mode, environment_id=body.environment_id, target_role=body.target_role,
            authentication=body.authentication, limits=body.limits,
            survey_grant_id=body.survey_grant_id,
            observation_ids=body.observation_ids,
            input_versions=[contracts.FrozenVersion(asset_id=a.id, version_id=v.id, sha256=v.sha256) for v, a in refs],
            capabilities=contracts.available(body.role))
    except ValidationError:
        require(False, "STAGE_CONTRACT_INVALID", 422)
    contracts.check_deadline(envelope)
    reason = {"operation": "BROWSER_CAPABILITY_NOT_DELIVERED", "verification": "BUSINESS_VERIFIER_NOT_DELIVERED"}.get(body.role)
    if body.role == "operation" and body.mode == "survey" and body.survey_grant_id:
        from app.survey import grant
        await grant(session, envelope)
        reason = None
    payload = envelope.model_dump(mode="json")
    row = WorkflowStage(id=sid, workflow_id=workflow.id, role=body.role, mode=body.mode,
        state="blocked" if reason else "queued", revision=1, attempt=0, contract=payload,
        contract_sha256=digest(payload), reason=reason, request_key=body.request_key, request_sha256=fingerprint)
    session.add(row)
    await session.flush()
    from app import workflow_budget
    await workflow_budget.add_stage(session, workflow, row, body.limits)
    submission = {"contract_sha256": row.contract_sha256, "state": row.state}
    submitter = workflow.created_by if actor == "system:dag" else actor
    binding = await report_preferences.bind(session, submitter, workflow.project_id, body)
    if binding:
        submission["report_preference"] = binding
    event(session, workflow, "stage_created", actor, submission, row)
    return row, False


def envelope_for(task):
    require(digest(task.contract) == task.contract_sha256, "TASK_CONTRACT_CHANGED")
    envelope = contracts.Envelope.model_validate(task.contract)
    require(envelope.stage_id == task.id and envelope.workflow_id == task.workflow_id
            and envelope.role == task.role and envelope.mode == task.mode, "TASK_IDENTITY_MISMATCH")
    return envelope


async def validate_inputs(session, task, pid, *, current=True):
    envelope = envelope_for(task)
    require(envelope.project_id == pid, "TASK_PROJECT_MISMATCH", 403)
    if envelope.mode == "survey" and envelope.survey_grant_id:
        from app.survey import grant
        await grant(session, envelope)
    if envelope.environment_id is not None:
        environment = await session.get(Environment, envelope.environment_id)
        require(environment is not None and environment.project_id == pid, "ENVIRONMENT_OUTSIDE_PROJECT", 403)
    if envelope.target_role is not None:
        project = await session.get(Project, pid)
        require(envelope.target_role in project.roles, "TARGET_ROLE_NOT_CONFIGURED", 403)
    pending = []
    for ref in envelope.input_versions:
        value, asset = await version(session, pid, ref.version_id)
        from app.lifecycle import active
        await active(session, pid, "asset", asset.id)
        require(value.asset_id == ref.asset_id and value.sha256 == ref.sha256, "TASK_INPUT_HASH_MISMATCH")
        if current:
            require(value.number == asset.revision, "TASK_INPUT_SUPERSEDED")
        pending.extend(await dependencies(session, value.id))
    checked = set()
    while pending:
        parent_id = pending.pop()
        if parent_id in checked:
            continue
        checked.add(parent_id)
        parent, parent_asset = await version(session, pid, parent_id)
        await active(session, pid, "asset", parent_asset.id)
        if current:
            require(parent.number == parent_asset.revision, "TASK_DEPENDENCY_SUPERSEDED")
        pending.extend(await dependencies(session, parent.id))
    return envelope


async def claim(session, pid, sid, *, lease_seconds=60, queue_admitted=False):
    from app.config import get_settings
    require(not get_settings().enable_delivery_queue or queue_admitted, "QUEUE_ADMISSION_REQUIRED", 403)
    task, workflow = await stage(session, pid, sid)
    envelope = await validate_inputs(session, task, pid)
    if envelope.execution_work_id:
        from app.execution_runtime import validate
        await validate(session, pid, sid)
    contracts.check_deadline(envelope)
    contracts.verify_capabilities(envelope)
    from app import workflow_budget
    await workflow_budget.check(session, workflow, task)
    require(1 <= lease_seconds <= 300, "LEASE_DURATION_INVALID", 422)
    token = identity()
    changed = await session.execute(update(WorkflowStage).where(WorkflowStage.id == sid,
        WorkflowStage.revision == task.revision, WorkflowStage.state == "queued").values(
            state="running", owner=token, lease_expires_at=min(datetime.now(UTC) + timedelta(seconds=lease_seconds), envelope.limits.deadline),
            revision=task.revision + 1, attempt=task.attempt + 1, updated_at=datetime.now(UTC))
            .execution_options(synchronize_session=False))
    require(changed.rowcount == 1, "STAGE_ALREADY_OWNED_OR_NOT_QUEUED")
    await session.refresh(task)
    event(session, workflow, "stage_claimed", "system:worker", {"attempt": task.attempt}, task)
    return task, token


def owned(task, token):
    require(task.state == "running" and task.owner == token and token is not None, "STAGE_OWNERSHIP_LOST", 403)
    require(task.lease_expires_at is not None and utc(task.lease_expires_at) > datetime.now(UTC), "STAGE_LEASE_EXPIRED")


async def heartbeat(session, pid, sid, token, *, lease_seconds=60):
    task, _ = await stage(session, pid, sid)
    owned(task, token)
    envelope = envelope_for(task)
    contracts.check_deadline(envelope)
    require(1 <= lease_seconds <= 300, "LEASE_DURATION_INVALID", 422)
    changed = await session.execute(update(WorkflowStage).where(WorkflowStage.id == sid,
        WorkflowStage.owner == token, WorkflowStage.state == "running",
        WorkflowStage.lease_expires_at > datetime.now(UTC)).values(
            lease_expires_at=min(datetime.now(UTC) + timedelta(seconds=lease_seconds), envelope.limits.deadline))
            .execution_options(synchronize_session=False))
    require(changed.rowcount == 1, "STAGE_OWNERSHIP_LOST", 403)


async def transition(session, task, state, actor, workflow, *, expected, owner=None, reason=None, output=None):
    conditions = [WorkflowStage.id == task.id, WorkflowStage.revision == expected]
    if owner is not None:
        owned(task, owner)
        conditions.extend((WorkflowStage.owner == owner, WorkflowStage.state == "running",
                           WorkflowStage.lease_expires_at > datetime.now(UTC)))
    values = {"state": state, "revision": expected + 1, "owner": None, "lease_expires_at": None,
              "reason": reason, "updated_at": datetime.now(UTC)}
    if output is not None:
        values["output"] = output
    changed = await session.execute(update(WorkflowStage).where(*conditions).values(**values)
                                    .execution_options(synchronize_session=False))
    require(changed.rowcount == 1, "STAGE_REVISION_CONFLICT")
    event(session, workflow, "stage_transition", actor, {"from": task.state, "to": state, "reason": reason}, task)
    await session.refresh(task)


async def clarify(session, pid, sid, body, actor, *, owner=None):
    await lock_project(session, pid)
    fingerprint = digest({"stage": sid, "body": body.model_dump(), "actor": actor})
    prior = await session.scalar(select(WorkflowTodo).where(WorkflowTodo.request_key == body.request_key))
    if prior:
        require(prior.request_sha256 == fingerprint, "IDEMPOTENCY_KEY_REUSED")
        return prior, True
    task, workflow = await stage(session, pid, sid)
    await validate_inputs(session, task, pid)
    if owner:
        owned(task, owner)
    else:
        require(task.state in {"queued", "blocked"}, "STAGE_NOT_AVAILABLE_FOR_HUMAN_QUESTION")
    permitted = {v.version_id for v in envelope_for(task).input_versions}
    require(set(body.impact_versions) <= permitted, "CLARIFICATION_SCOPE_OUTSIDE_TASK", 403)
    require(bool(body.impact_versions), "CLARIFICATION_IMPACT_REQUIRED", 422)
    await transition(session, task, "waiting_human", actor, workflow, expected=body.expected_revision, owner=owner,
                     reason="BUSINESS_CLARIFICATION_REQUIRED")
    todo = WorkflowTodo(id=identity(), stage_id=sid, kind="clarification", state="open", revision=1,
        question=body.question, input_versions=task.contract["input_versions"], impact_versions=body.impact_versions,
        candidates=body.candidates, request_key=body.request_key, request_sha256=fingerprint)
    session.add(todo)
    await session.flush()
    event(session, workflow, "clarification_requested", actor, {"todo_id": todo.id, "impact_versions": body.impact_versions}, task)
    return todo, False


async def answer(session, pid, tid, body, actor):
    await lock_project(session, pid)
    todo = await session.get(WorkflowTodo, tid)
    require(todo is not None, "TODO_NOT_FOUND", 404)
    task, workflow = await stage(session, pid, todo.stage_id)
    fingerprint = digest({"todo": tid, "body": body.model_dump(), "actor": actor})
    if todo.answer is not None:
        require(todo.answer.get("request_sha256") == fingerprint, "TODO_ALREADY_DECIDED")
        return todo, True
    require(todo.kind == "clarification" and todo.state == "open", "TODO_NOT_A_CLARIFICATION")
    await validate_inputs(session, task, pid)
    require(task.state == "waiting_human", "STAGE_NOT_WAITING_FOR_ANSWER")
    result = {"text": body.answer, "actor": actor, "request_key": body.request_key,
              "request_sha256": fingerprint, "rule_approval": False}
    changed = await session.execute(update(WorkflowTodo).where(WorkflowTodo.id == tid,
        WorkflowTodo.revision == body.expected_revision, WorkflowTodo.state == "open").values(
            state="decided", revision=body.expected_revision + 1, answer=result).execution_options(synchronize_session=False))
    require(changed.rowcount == 1, "TODO_REVISION_CONFLICT")
    reason = runtime_block_reason(task)
    await transition(session, task, "blocked" if reason else "queued", actor, workflow,
                     expected=body.expected_stage_revision, reason=reason)
    event(session, workflow, "clarification_answered", actor, {"todo_id": tid, "answer": result}, task)
    await session.refresh(todo)
    return todo, False


async def finish(session, pid, sid, token, output):
    task, workflow = await stage(session, pid, sid)
    owned(task, token)
    envelope = await validate_inputs(session, task, pid)
    contracts.check_deadline(envelope)
    contracts.verify_capabilities(envelope)
    payload = contracts.validate_output(envelope, output)
    if envelope.role == "requirements":
        for rule in payload["rules"]:
            for citation in rule["sources"]:
                source, asset = await version(session, pid, citation["version_id"])
                require(asset.kind == "source", "RULE_CITATION_MUST_BE_SOURCE", 422)
                text_value = source.content.get("text")
                if text_value is None and source.source is not None and source.content.get("filename", "").endswith((".md", ".txt")):
                    text_value = source.source.decode("utf-8", errors="replace")
                require(isinstance(text_value, str), "SOURCE_TEXT_NOT_AVAILABLE")
                require(citation["quote"] in text_value, "CITATION_QUOTE_NOT_FOUND", 422)
    if envelope.role in {"operation", "verification"}:
        event_ids = (payload.get("action_event_ids", []) + payload.get("observation_event_ids", [])
                     + payload.get("evidence_event_ids", []))
        for eid in event_ids:
            captured = await session.get(WorkflowEvent, eid)
            require(captured is not None and captured.stage_id == sid and captured.workflow_id == workflow.id
                    and captured.event == "trusted_observation" and captured.data.get("attempt") == task.attempt,
                    "EVIDENCE_EVENT_OUTSIDE_CURRENT_ATTEMPT", 403)
    await transition(session, task, "completed", "system:agent", workflow, expected=task.revision,
                     owner=token, output={"kind": "agent_draft", "content": payload, "formal_approval": False,
                                          "contract_sha256": task.contract_sha256, "attempt": task.attempt})
    return task


async def admit_tool(session, pid, sid, token, name, arguments):
    await lock_project(session, pid)
    task, workflow = await stage(session, pid, sid)
    owned(task, token)
    envelope = await validate_inputs(session, task, pid)
    contracts.check_deadline(envelope)
    contracts.verify_capabilities(envelope)
    tool = contracts.TOOLS.get(name)
    require(tool is not None and name in {ref.name for ref in envelope.capabilities}, "TOOL_NOT_GRANTED", 403)
    # Serialize tool admission against another call by the same stage owner.
    admission = await session.execute(update(WorkflowStage).where(WorkflowStage.id == sid,
        WorkflowStage.owner == token, WorkflowStage.state == "running",
        WorkflowStage.lease_expires_at > datetime.now(UTC)).values(
            revision=WorkflowStage.revision).execution_options(synchronize_session=False))
    require(admission.rowcount == 1, "STAGE_OWNERSHIP_LOST", 403)
    used = await session.scalar(select(func.count()).select_from(WorkflowEvent).where(
        WorkflowEvent.stage_id == sid, WorkflowEvent.event == "tool_admitted"))
    require(used < envelope.limits.max_steps, "TOOL_STEP_BUDGET_EXHAUSTED")
    from app import workflow_budget
    budgets = await workflow_budget.check(session, workflow, task)
    total = next(b for b in budgets if b.id == workflow.id)
    total_steps = await session.scalar(select(func.count()).select_from(WorkflowEvent).where(
        WorkflowEvent.workflow_id == workflow.id, WorkflowEvent.event == "tool_admitted"))
    require(total_steps < contracts.Limits.model_validate(total.limits).max_steps, "WORKFLOW_TOOL_BUDGET_EXHAUSTED")
    event(session, workflow, "tool_admitted", "system:tool-registry", {"tool": name, "attempt": task.attempt}, task)
    return task, workflow, envelope, tool, tool.schema.model_validate(arguments)


async def invoke_tool(session, pid, sid, token, name, arguments):
    require(name != "knowledge.search" or arguments.get("mode", "hybrid") == "keyword", "RETRIEVAL_USE_DURABLE_TOOL_RUNNER")
    task, workflow, envelope, tool, parsed = await admit_tool(session, pid, sid, token, name, arguments)
    result = await tool.handler(session, envelope, parsed)
    if name in {"source.chunks", "source.read"}:
        event(session, workflow, "source_read_receipt", "system:tool-registry", {
            "tool": name, "attempt": task.attempt, "version_id": parsed.version_id,
            "sha256": result["sha256"], "offset": result["offset"],
            "next_offset": result["next_offset"],
            "chunk_sha256": [c["sha256"] for c in result.get("chunks", [])]}, task)
    if name == "clarification.request":
        body = ClarificationInput(expected_revision=task.revision, **arguments)
        todo, replayed = await clarify(session, pid, sid, body, "system:agent", owner=token)
        return {"todo_id": todo.id, "replayed": replayed, "state": "waiting_human"}
    return result


async def run_tool(pid, sid, token, name, arguments):
    from app.db import db_session
    if name == "survey.inspect":
        from app.survey import inspect_tool
        return await inspect_tool(pid, sid, token, arguments)
    if name != "knowledge.search":
        async with db_session(fenced=False) as session:
            return await invoke_tool(session, pid, sid, token, name, arguments)
    from app import retrieval, workflow_context
    async with db_session(fenced=False) as session:
        _, _, envelope, _, parsed = await admit_tool(session, pid, sid, token, name, arguments)
        values = await workflow_context.scope(session, envelope)
        prepared = await retrieval.prepare(session, pid, list(values), parsed)
    query_vector = await retrieval.compute(prepared)
    async with db_session(fenced=False) as session:
        await lock_project(session, pid)
        task, workflow = await stage(session, pid, sid)
        owned(task, token)
        envelope = await validate_inputs(session, task, pid)
        contracts.check_deadline(envelope)
        contracts.verify_capabilities(envelope)
        from app.workflow_budget import check
        await check(session, workflow, task)
        result = await retrieval.finish(session, prepared, query_vector, stage_id=sid)
        event(session, workflow, "tool_completed", "system:tool-registry", {"tool": name, "retrieval_id": result["retrieval_id"]}, task)
        return result


async def begin_action(session, pid, sid, token, action_key, intent):
    task, workflow = await stage(session, pid, sid)
    owned(task, token)
    envelope = await validate_inputs(session, task, pid)
    contracts.check_deadline(envelope)
    contracts.verify_capabilities(envelope)
    require(task.role == "operation" and task.mode == "execute", "ROLE_CANNOT_WRITE_BUSINESS", 403)
    declared = next((a for a in envelope.actions if a.id == action_key), None)
    require(declared is not None and declared.approved_input == intent, "ACTION_NOT_IN_FROZEN_CONTRACT", 403)
    prior = await session.scalar(select(WorkflowAction).where(WorkflowAction.stage_id == sid,
        WorkflowAction.attempt == task.attempt, WorkflowAction.action_key == action_key))
    require(prior is None, "ACTION_ALREADY_HAS_INTENT_DO_NOT_REPLAY")
    action = WorkflowAction(id=identity(), stage_id=sid, attempt=task.attempt, action_key=action_key,
                            state="intent", intent=intent, protected=True, revision=1, evidence=[])
    session.add(action)
    await session.flush()
    event(session, workflow, "action_intent", "system:collector", {"action_id": action.id, "attempt": task.attempt}, task)
    return action


async def recover_expired(session, workflow):
    tasks = list(await session.scalars(select(WorkflowStage).where(WorkflowStage.workflow_id == workflow.id,
        WorkflowStage.state == "running", WorkflowStage.lease_expires_at <= datetime.now(UTC))))
    recovered = []
    for task in tasks:
        await transition(session, task, "needs_verification", "system:recovery", workflow,
                         expected=task.revision, reason="WORKER_LOST_RESULT_UNKNOWN")
        await session.execute(update(WorkflowAction).where(WorkflowAction.stage_id == task.id,
            WorkflowAction.state == "intent").values(state="unknown", protected=True, revision=WorkflowAction.revision + 1))
        todo = WorkflowTodo(id=identity(), stage_id=task.id, kind="recovery", state="open", revision=1,
            question="执行已中断，请核验进程与已发生的动作后继续或放弃。", input_versions=task.contract["input_versions"],
            impact_versions=[v["version_id"] for v in task.contract["input_versions"]], candidates=[],
            request_key=f"recovery:{task.id}:{task.attempt}", request_sha256=digest({"stage": task.id, "attempt": task.attempt}))
        session.add(todo)
        recovered.append(task.id)
    return recovered


async def resolve_action(session, pid, aid, body, actor):
    action = await session.get(WorkflowAction, aid)
    require(action is not None, "ACTION_NOT_FOUND", 404)
    task, workflow = await stage(session, pid, action.stage_id)
    require(task.state == "needs_verification" and action.state in {"unknown", "intent"}, "ACTION_NOT_AWAITING_VERIFICATION")
    require(body.decision == "abandon" or bool(body.evidence_refs) and all(e.strip() for e in body.evidence_refs),
            "ACTION_VERIFICATION_EVIDENCE_REQUIRED", 422)
    if task.contract.get("execution_work_id"):
        from app.execution_recovery import validate_resolution
        await validate_resolution(session, pid, task, action, body)
    changed = await session.execute(update(WorkflowAction).where(WorkflowAction.id == aid,
        WorkflowAction.revision == body.expected_revision).values(state="abandoned_unverified" if body.decision == "abandon"
        else "verified_" + body.decision, evidence=body.evidence_refs, protected=body.decision == "abandon",
        revision=body.expected_revision + 1).execution_options(synchronize_session=False))
    require(changed.rowcount == 1, "ACTION_REVISION_CONFLICT")
    event(session, workflow, "action_human_resolution", actor,
          {"action_id": aid, "decision": body.decision, "evidence_refs": body.evidence_refs}, task)
    await session.refresh(action)
    return action


async def resolve_recovery(session, pid, sid, body, actor):
    task, workflow = await stage(session, pid, sid)
    require(task.state == "needs_verification", "STAGE_NOT_AWAITING_VERIFICATION")
    require(all(e.strip() for e in body.evidence_refs), "RECOVERY_EVIDENCE_REQUIRED", 422)
    recovery_reason = None
    if body.decision == "resume":
        if task.contract.get("execution_work_id"):
            from app.execution_recovery import prepare_resume
            recovery_reason = await prepare_resume(session, pid, task, body.evidence_refs, actor)
        protected = await session.scalar(select(WorkflowAction.id).where(WorkflowAction.stage_id == sid,
                                          WorkflowAction.protected == True).limit(1))
        require(protected is None, "UNKNOWN_ACTION_STILL_PROTECTED")
        await validate_inputs(session, task, pid)
        contracts.check_deadline(envelope_for(task))
    reason = recovery_reason or runtime_block_reason(task)
    new_state = "cancelled" if body.decision == "abandon" else "blocked" if reason else "queued"
    await transition(session, task, new_state, actor, workflow, expected=body.expected_revision, reason=reason)
    todos = list(await session.scalars(select(WorkflowTodo).where(WorkflowTodo.stage_id == sid,
                         WorkflowTodo.kind == "recovery", WorkflowTodo.state == "open")))
    for todo in todos:
        todo.state, todo.revision = "decided", todo.revision + 1
        todo.answer = {"decision": body.decision, "actor": actor, "evidence_refs": body.evidence_refs}
    event(session, workflow, "recovery_human_decision", actor, body.model_dump(), task)
    if task.contract.get("execution_work_id") and new_state == "queued":
        from app.design_runtime import enqueue
        await enqueue(session, pid, sid)
    return task


async def detail(session, workflow):
    tasks = list(await session.scalars(select(WorkflowStage).where(WorkflowStage.workflow_id == workflow.id)
                                       .order_by(WorkflowStage.created_at, WorkflowStage.id)))
    ids = [t.id for t in tasks]
    todos = list(await session.scalars(select(WorkflowTodo).where(WorkflowTodo.stage_id.in_(ids))
                                       .order_by(WorkflowTodo.created_at))) if ids else []
    events = list(await session.scalars(select(WorkflowEvent).where(WorkflowEvent.workflow_id == workflow.id)
                                       .order_by(WorkflowEvent.created_at, WorkflowEvent.id)))
    actions = list(await session.scalars(select(WorkflowAction).where(WorkflowAction.stage_id.in_(ids)))) if ids else []
    def record(row, fields):
        return {key: utc(value) if isinstance(value := getattr(row, key), datetime) else value for key in fields}
    from app import workflow_budget
    return {"id": workflow.id, "name": workflow.name, "input_versions": workflow.input_versions,
        "budgets": await workflow_budget.status(session, workflow),
        "created_by": workflow.created_by, "created_at": utc(workflow.created_at).isoformat(),
        "stages": [record(t, ("id", "role", "mode", "state", "revision", "attempt", "reason", "contract", "contract_sha256", "output")) for t in tasks],
        "todos": [record(t, ("id", "stage_id", "kind", "state", "revision", "question", "input_versions", "impact_versions", "candidates", "answer")) for t in todos],
        "events": [record(e, ("id", "stage_id", "event", "actor", "data", "created_at")) for e in events],
        "actions": [record(a, ("id", "stage_id", "attempt", "action_key", "state", "intent", "evidence", "protected", "revision")) for a in actions]}
