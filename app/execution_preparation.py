"""Versioned preparation and manual binding; uncertain writes never auto-replay."""
from datetime import UTC, datetime

from pydantic import Field
from sqlalchemy import select

from app import product_assets as a, execution_targets as targets, execution_admission as gate, workflow_queue as q
from app.db import db_session
from app.models import ExecutionBinding, DeliveryServiceJob, WorkflowDispatch

HANDLER = "preparation.v1"


class BindingInput(a.Input):
    target_id: str
    case_version_id: str
    object_id: str | None = Field(default=None, min_length=1, max_length=100)
    namespace: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    request_key: str = Field(min_length=8, max_length=100)


def history(row, event, **data):
    row.history = [*row.history, {"event": event, "at": datetime.now(UTC).isoformat(), **data}]
    row.revision += 1


def check_initial(case, facts, adapter):
    policy = case.runtime_checks
    a.require(policy is not None, "MACHINE_READABLE_INITIAL_AND_PRESERVATION_CHECKS_REQUIRED")
    a.require(set(policy.initial_fields) <= adapter.fact_fields and set(policy.unchanged_fields) <= adapter.fact_fields,
        "BINDING_CHECK_FIELD_NOT_SUPPORTED")
    a.require(all(type(facts["object"].get(k)) is type(v) and facts["object"][k] == v
        for k, v in policy.initial_fields.items()), "BOUND_OBJECT_INITIAL_STATE_MISMATCH")


async def create(session, pid, plan_id, body, actor):
    from app.execution_runtime import w_case
    await a.lock_scope(session, pid)
    fingerprint = a.digest({"plan_id": plan_id, "body": body.model_dump(), "actor": actor})
    prior = await session.scalar(select(ExecutionBinding).where(ExecutionBinding.request_key == body.request_key))
    if prior:
        a.require(prior.project_id == pid and prior.fingerprint == fingerprint, "IDEMPOTENCY_KEY_REUSED")
        return prior
    plan = await gate.load(session, pid, plan_id)
    row, adapter, target = await targets.load(session, pid, body.target_id)
    a.require(row.environment_id == plan.payload["environment"]["id"] and target["build_id"] == plan.payload["declared_build"],
        "BINDING_TARGET_PLAN_MISMATCH")
    selected = next((c for c in plan.payload["cases"] if c["version_id"] == body.case_version_id), None)
    a.require(selected is not None, "BINDING_CASE_NOT_IN_PLAN")
    case = w_case(selected["semantics"])
    await targets.authorize_case(session, pid, target, body.case_version_id, case.target_role)
    a.require(case.runtime_checks is not None, "MACHINE_READABLE_INITIAL_AND_PRESERVATION_CHECKS_REQUIRED")
    errors = await gate.current_reasons(session, pid, plan.payload)
    # Preparation has its own capability barrier; D04 may not be installed yet.
    unrelated = {"EXECUTION_CAPABILITY_UNAVAILABLE", "FROZEN_CAPABILITY_CHANGED_OR_MISSING"}
    a.require(not [e for e in errors if e["code"] not in unrelated], "BINDING_PLAN_NOT_ADMISSIBLE")
    actual = await adapter.build(target)
    a.require(actual.get("build_id") == target["build_id"] and actual.get("data_generation") == target["data_generation"],
        "BINDING_ACTUAL_TARGET_DRIFT")
    binding_id = a.identity()
    mode = case.preparation_mode
    if mode == "template":
        a.require(body.object_id is None and body.namespace is None and case.preparation is not None,
            "PREPARATION_INPUT_MUST_BE_FROZEN")
        expected_name = f"target.{row.id}.preparation"
        a.require(case.preparation.name == expected_name and case.preparation.version == "1", "PREPARATION_TEMPLATE_NOT_INSTALLED")
        frozen = next((c for c in plan.payload["capabilities"] if c["kind"] == "preparation" and c["name"] == expected_name), None)
        cap = gate.CAPABILITIES.get(("preparation", expected_name, "1"))
        a.require(cap is not None and frozen == {**cap.snapshot(), "installed": True}, "PREPARATION_IMPLEMENTATION_DRIFT")
        parameters = adapter.validate_seed(case.preparation.parameters, case.actions)
        namespace, object_id = "tp_" + binding_id, None
    else:
        a.require(body.namespace is not None and body.object_id is not None, "MANUAL_OBJECT_BINDING_REQUIRED")
        parameters, namespace, object_id = {}, body.namespace, body.object_id
    descriptor = {"mode": mode, "target_id": row.id, "target_revision": row.revision,
        "target_configuration_sha256": a.digest(row.configuration), "parameters": parameters,
        "case_sha256": a.digest(case.model_dump()), "actor": actor, "technical_only": target["technical_only"]}
    binding = ExecutionBinding(id=binding_id, project_id=pid, target_id=row.id, plan_id=plan.id,
        case_version_id=body.case_version_id, namespace=namespace, object_id=object_id, state="intent",
        descriptor=descriptor, sha256=a.digest(descriptor), initial_facts=None, consumers={},
        evidence_sealed=False, keep_on_failure=True, history=[], revision=1, request_key=body.request_key, fingerprint=fingerprint)
    session.add(binding)
    if mode == "manual_binding":
        facts = await adapter.facts(target, object_id, namespace)
        check_initial(case, facts, adapter)
        binding.state, binding.initial_facts = "ready", facts
        history(binding, "manual_binding_verified")
    else:
        current = await q.gate(session)
        from sqlalchemy import func
        count = await session.scalar(select(func.count()).select_from(WorkflowDispatch).where(WorkflowDispatch.state.in_(q.ACTIVE)))
        a.require(count < current.configuration["backlog_limit"], "DELIVERY_BACKLOG_FULL", 429)
        contract = {"handler": HANDLER, "binding_id": binding.id, "project_id": pid, "descriptor_sha256": binding.sha256,
            "deadline": plan.payload["limits"]["deadline"]}
        job = DeliveryServiceJob(id=a.identity(), project_id=pid, version_id=body.case_version_id, handler=HANDLER,
            contract=contract, contract_sha256=a.digest(contract), state="queued", revision=1, attempt=0,
            history=[], request_key="prepare:" + body.request_key, request_sha256=fingerprint)
        session.add(job)
        await session.flush()
        binding.service_id = job.id
        session.add(WorkflowDispatch(id=a.identity(), service_id=job.id, generation=1, epoch=current.epoch,
            queue="control", handler=HANDLER, payload={}, state="pending"))
        history(binding, "preparation_intent_recorded", service_id=job.id)
    await session.flush()
    return binding


async def validate_job(session, job):
    from app.execution_runtime import w_case
    a.require(a.digest(job.contract) == job.contract_sha256 and job.contract["handler"] == HANDLER, "PREPARATION_CONTRACT_CHANGED")
    binding = await session.get(ExecutionBinding, job.contract["binding_id"])
    a.require(binding is not None and binding.project_id == job.project_id and binding.service_id == job.id
        and binding.state == "intent" and binding.sha256 == a.digest(binding.descriptor) == job.contract["descriptor_sha256"],
        "PREPARATION_STATE_UNKNOWN_DO_NOT_REPLAY")
    plan = await gate.load(session, binding.project_id, binding.plan_id)
    a.require(datetime.fromisoformat(job.contract["deadline"]) > datetime.now(UTC), "PREPARATION_DEADLINE_EXCEEDED")
    errors = await gate.current_reasons(session, job.project_id, plan.payload)
    a.require(not [e for e in errors if e["code"] not in {"EXECUTION_CAPABILITY_UNAVAILABLE", "FROZEN_CAPABILITY_CHANGED_OR_MISSING"}],
        "PREPARATION_PLAN_NOT_ADMISSIBLE")
    row, adapter, target = await targets.load(session, job.project_id, binding.target_id)
    a.require(row.revision == binding.descriptor["target_revision"] and a.digest(row.configuration) == binding.descriptor["target_configuration_sha256"],
        "PREPARATION_TARGET_DRIFT")
    cap = gate.CAPABILITIES.get(("preparation", f"target.{row.id}.preparation", "1"))
    frozen = next((c for c in plan.payload["capabilities"] if c["kind"] == "preparation"), None)
    a.require(cap is not None and {**cap.snapshot(), "installed": True} == frozen, "PREPARATION_IMPLEMENTATION_DRIFT")
    case = w_case(next(c["semantics"] for c in plan.payload["cases"] if c["version_id"] == binding.case_version_id))
    adapter.validate_seed(binding.descriptor["parameters"], case.actions)
    return binding, case, adapter, target


async def run(ticket_id, jid, pid, owner):
    from app import workflows as w, delivery_services as services
    async with db_session(fenced=False) as session:
        await q.gate(session)
        job = await session.get(DeliveryServiceJob, jid)
        w.owned(job, owner)
        binding, case, adapter, target = await validate_job(session, job)
        binding.state = "unknown"
        history(binding, "preparation_send_boundary", owner=owner)
        namespace, bid, parameters = binding.namespace, binding.id, binding.descriptor["parameters"]
    # The durable unknown boundary commits before the first external write.
    try:
        actual = await adapter.build(target)
        a.require(actual.get("build_id") == target["build_id"] and actual.get("data_generation") == target["data_generation"], "TARGET_BUILD_DRIFT")
        object_id = await adapter.prepare(target, namespace, bid, parameters)
        facts = await adapter.facts(target, object_id, namespace)
        check_initial(case, facts, adapter)
        error = None
    except Exception:
        object_id, facts, error = None, None, "PREPARATION_OUTCOME_UNKNOWN_REQUIRES_HUMAN_READBACK"
    async with db_session(fenced=False) as session:
        await q.gate(session)
        job = await session.get(DeliveryServiceJob, jid)
        w.owned(job, owner)
        ticket = await session.get(WorkflowDispatch, ticket_id)
        binding = await session.get(ExecutionBinding, bid)
        if error or ticket.state == "cancelling":
            job.state, ticket.state, job.reason = "needs_verification", "unknown", error or "PREPARATION_CANCELLED_OUTCOME_REQUIRES_READBACK"
            history(binding, "unknown_result_preserved", reason=job.reason)
        else:
            binding.object_id, binding.initial_facts, binding.state = object_id, facts, "ready"
            job.state = ticket.state = "completed"
            job.result = {"binding_id": bid, "object_id": object_id, "namespace": namespace}
            history(binding, "preparation_confirmed", object_id=object_id)
        job.owner = job.lease_expires_at = None
        job.revision += 1
        services.audit(job, job.state, binding_id=bid)
        return job.state


async def cleanup_reasons(session, binding):
    reasons = []
    if binding.state != "ready":
        reasons.append("BINDING_NOT_CONFIRMED")
    if any(v not in {"completed", "cancelled_no_longer_needed"} for v in binding.consumers.values()):
        reasons.append("OBJECT_STILL_HAS_CONSUMERS")
    if not binding.evidence_sealed:
        reasons.append("REQUIRED_EVIDENCE_NOT_SEALED")
    if binding.keep_on_failure and any(v == "failed" for v in binding.consumers.values()):
        reasons.append("KEEP_FAILED_OBJECT")
    from app.models import WorkflowAction, WorkflowStage
    protected = await session.scalar(select(WorkflowAction.id).join(WorkflowStage, WorkflowStage.id == WorkflowAction.stage_id)
        .where(WorkflowStage.work_project_id == binding.project_id, WorkflowAction.protected == True,
            WorkflowStage.work_descriptor["binding_id"].as_string() == binding.id).limit(1))
    if protected:
        reasons.append("UNKNOWN_OR_PROTECTED_WRITE")
    return reasons


class BindingResolution(a.Input):
    expected_revision: int = Field(ge=1)
    object_id: str = Field(min_length=1, max_length=100)
    no_inflight_preparation_attested: bool
    reason: str = Field(min_length=1, max_length=4000)


async def resolve(session, pid, bid, body, actor):
    await a.lock_scope(session, pid)
    binding = await session.get(ExecutionBinding, bid)
    a.require(binding is not None and binding.project_id == pid, "BINDING_NOT_IN_PROJECT", 404)
    a.require(binding.revision == body.expected_revision and binding.state == "unknown", "BINDING_REVISION_OR_STATE_CONFLICT")
    a.require(body.no_inflight_preparation_attested, "PREPARATION_MAY_STILL_BE_INFLIGHT")
    job = await session.get(DeliveryServiceJob, binding.service_id)
    a.require(job is not None and job.owner is None and job.state == "needs_verification", "PREPARATION_OWNER_NOT_RELEASED")
    from app.execution_runtime import w_case
    plan = await gate.load(session, pid, binding.plan_id)
    case = w_case(next(c["semantics"] for c in plan.payload["cases"] if c["version_id"] == binding.case_version_id))
    _, adapter, target = await targets.load(session, pid, binding.target_id)
    facts = await adapter.facts(target, body.object_id, binding.namespace)
    check_initial(case, facts, adapter)
    binding.object_id, binding.initial_facts, binding.state = body.object_id, facts, "ready"
    history(binding, "human_readback_adopted", actor=actor, reason=body.reason, facts=facts)
    job.state, job.reason = "completed", "HUMAN_READBACK_CONFIRMED"
    for ticket in await session.scalars(select(WorkflowDispatch).where(WorkflowDispatch.service_id == job.id, WorkflowDispatch.state == "unknown")):
        ticket.state = "completed"
    return binding
