"""Bounded complete-read generation; raw provider responses and drafts remain separate."""
import json

from pydantic import Field
from sqlalchemy import select

from app import product_assets as a, workflows as w, agent_contracts as c
from app.config import get_settings
from app.db import db_session
from app.models import DesignIssue, SurveyCapture, WorkflowModelCall
from app.test_design import FunctionalCase


class DetailedCase(c.CandidateCase):
    key: str = Field(min_length=1, max_length=100)
    plan: FunctionalCase


class DetailedDesign(c.DesignOutput):
    cases: list[DetailedCase] = Field(max_length=30)
    questions: list[str] = Field(default_factory=list, max_length=0)


async def prepare(pid, sid, owner):
    from app.workflow_context import scope
    async with db_session(fenced=False) as session:
        task, _ = await w.stage(session, pid, sid)
        envelope = await w.validate_inputs(session, task, pid)
        w.owned(task, owner)
        values = await scope(session, envelope)
        pending_issues, historical_conditions = [], []
        if task.role == "design":
            from app.design_issues import relevant_open, present
            for issue in await relevant_open(session, pid, set(values), business_only=False):
                origin_task, _ = await w.stage(session, pid, issue.stage_id)
                origin = w.envelope_for(origin_task)
                item = {**present(issue), "original_execution_context": {
                    "environment_id": origin.environment_id, "target_role": origin.target_role}}
                historical = issue.kind != "business" and (
                    origin.environment_id is not None and origin.environment_id != envelope.environment_id
                    or origin.target_role is not None and origin.target_role != envelope.target_role)
                (historical_conditions if historical else pending_issues).append(item)
        selected = [(v.id, asset.kind) for v, asset in values.values()]
        from app.design_issues import clarification_scope
        question_scope = await clarification_scope(session, envelope)
        execution_context = {"environment_id": envelope.environment_id, "target_role": envelope.target_role,
            "target": None, "capabilities": [], "execution_authorized": False}
        if envelope.environment_id is not None:
            from app.models import ExecutionTarget, Environment
            from app.execution_targets import refresh
            from app.execution_admission import CAPABILITIES
            environment = await session.get(Environment, envelope.environment_id)
            a.require(environment is not None and environment.project_id == pid, "ENVIRONMENT_OUTSIDE_PROJECT", 403)
            await refresh(session, environment.id)
            target = await session.scalar(select(ExecutionTarget).where(ExecutionTarget.environment_id == environment.id,
                ExecutionTarget.project_id == pid, ExecutionTarget.enabled == True))
            if target:
                from app.execution_targets import load
                _, adapter, bound = await load(session, pid, target.id)
                execution_context["target"] = {"id": target.id, "build_id": target.configuration["build_id"],
                    "adapter": target.configuration["adapter"], "origin": target.configuration["origin"],
                    "roles": sorted(bound["secrets"]["roles"]), "business_readback_fields": sorted(adapter.fact_fields),
                    "design_bindings": getattr(adapter, "design_bindings", {})}
                execution_context["capabilities"] = [cap.snapshot() for key, cap in sorted(CAPABILITIES.items())
                    if key[1].startswith(f"target.{target.id}.")]
        coverage_obligations = [{"version_id": v.id, "obligations": v.content.get("coverage_obligations", [])}
            for v, asset in values.values() if asset.kind == "rule" and v.id in {r.version_id for r in envelope.input_versions}]
        schema = c.RequirementsOutput if task.role == "requirements" else DetailedDesign
        observation_ids, scope_ids = envelope.observation_ids, set(values)
    readings = []
    for vid, kind in selected:
        offset, chunks = 0, []
        while offset is not None:
            read = await w.run_tool(pid, sid, owner, "source.chunks", {"version_id": vid, "offset": offset, "limit": 50})
            chunks.extend(read["chunks"])
            offset = read["next_offset"]
        readings.append({"version_id": vid, "kind": kind, "sha256": read["sha256"], "chunks": chunks, "complete": True,
            "parse_warnings": read["parse_warnings"]})
    observations, answers = [], []
    async with db_session(fenced=False) as session:
        for oid in observation_ids:
            capture = await session.get(SurveyCapture, oid)
            a.require(capture is not None, "SURVEY_CAPTURE_NOT_FOUND", 404)
            task, _ = await w.stage(session, pid, capture.stage_id)
            from app.survey import grant
            await grant(session, w.envelope_for(task))
            a.require({v.version_id for v in w.envelope_for(task).input_versions} <= scope_ids, "OBSERVATION_INPUT_SCOPE_MISMATCH", 403)
            a.require(capture.sha256 == a.digest(capture.payload), "SURVEY_EVIDENCE_CHANGED")
            observations.append({"capture_id": oid, "authority": "page_observation", "payload": capture.payload})
        for issue in await session.scalars(select(DesignIssue).where(DesignIssue.project_id == pid, DesignIssue.state == "answered")):
            if set(issue.scope["impact_versions"]) & {vid for vid, _ in selected}:
                answers.append({"question": issue.question, "answer": issue.answer, "scope": issue.scope, "rule_approval": False})
    return {"instruction": "Return only one JSON object matching output_schema. Read every provided structural chunk. "
        "Use exact original quotes for each candidate rule; do not invent source text. Expose conflicting or missing semantics "
        "as scoped issues, with impact_versions and candidate_keys. Page observations suggest entrances, never override business rules. "
        "For new outputs set the legacy questions array to []; put every question in typed issues with kind "
        "business, capability or page_entry. Missing bindings and selectors are not business ambiguity. "
        "Every issue.candidate_keys must be a subset of keys actually present in this response's cases array; "
        "when no case was generated for an unresolved scenario, use candidate_keys: [] and describe the prospective scenario in candidates. "
        "Design only the explicit input rule versions and their coverage obligations. Ancestor source passages provide provenance, "
        "not additional task scope: do not raise issues about unrelated sibling rules merely because they occur in a readable source. "
        "Use clarification_scope to map readable source questions to explicit task inputs; this grants no edit or approval permission. "
        "Case plans must copy their enclosing rule_version_ids, preconditions, steps and expected exactly. "
        "Each case must declare concrete assertions, authentication, fixed or typed variable data, required actions and proof, "
        "forbidden effects and versioned capability requirements. Missing capability versions may be 'unresolved'; do not claim implementation exists. "
        "Every case plan requires capability declarations for all four kinds: verification, assertion, evidence, execution. "
        "Template cases additionally require preparation. Include each required kind even when its binding is missing, "
        "using version 'unresolved' and an explicit capability issue; never omit a required kind. "
        "Authentication constraints: expected_transition login or rejection requires initial_state unauthenticated, "
        "allow_session_reuse false and allow_refresh false. Logout or expiry requires allow_login false and "
        "allow_refresh false. Never refresh or self-heal an authentication test. For multiple independent sessions, "
        "declare the session-isolation capability unresolved unless its exact installed binding is supplied. "
        "Do not approve anything or resolve business ambiguity yourself. Keep prose in Chinese. Return at most 12 rules or 8 cases. "
        "pending_design_issues are unresolved constraints, not answers. Preserve their identities and scope; "
        "do not infer that generating a revision resolves them. Draft only semantics supported by confirmed inputs "
        "and scoped_human_answers. Leave affected ambiguities as typed issues. Revision generation grants no "
        "rule/case approval, execution authorization or permission to bypass the review and admission gates. "
        "execution_authorized=false is expected during design. Future case review, preparation, object binding and execution admission "
        "are lifecycle prerequisites, not missing implementation capabilities. State them as preconditions; do not create a capability "
        "issue solely because this draft has not yet been approved or bound. A genuinely unsupported operation remains an issue. "
        "historical_execution_conditions concern a different original environment or target role. They remain open "
        "for that original context; do not copy their old missing-capability assertions onto the current installed target. "
        "For current drafts derive capability needs from execution_context and selected_observations. Prefer exact installed "
        "capability names and versions when their supplied contract supports the required operation. Existing questions "
        "are not authoritative determinations that the current implementation lacks a feature. Business ambiguity remains pending across environments. "
        "business_field parameters.field must be an exact business_readback_fields name, never Chinese prose or an invented "
        "logical predicate. Use typed structured assertions for raw data paths. If no supported executable mapping is available, "
        "record a capability issue instead of inventing a business field or presenting a semantic placeholder as an executable case. "
        "Cover every supplied coverage obligation with explicit steps and expected results; separate incompatible initial conditions. "
        "For new cases use functional-case-v2: declare case channel ui/api/mixed and each action channel ui/api. "
        "Provide coverage_claims for each claimed obligation, identifying rule_version_id, obligation_id, zero-based precondition_indices, "
        "step_indices, expected_indices, action_ids, assertion_ids and evidence labels. These are pending human review, not proof of a pass. "
        "Each coverage_claim.evidence must be a subset of the evidence labels declared by the assertions selected in that claim's "
        "assertion_ids. required_evidence lists collection requirements separately: do not copy login, request or snapshot labels "
        "into a coverage claim unless a selected assertion actually references those exact labels. "
        "Require business_request in the relevant action's evidence_required. The browser records it during the action. "
        "In result_evidence require only labels collected after the actions, such as business for an order readback. "
        "Use bindings only for trusted initial facts, earlier observed action_response/action_input or generated API body.request_key; "
        "reference them with the exact object {\"$binding\":\"name\"}. Never invent a future response or dynamically compose a URL. "
        "Do not claim a link proves coverage. Preserve unresolved capability conditions. Assertion parameters must exactly match their typed schema; "
        "no extra comparison/metric/verification keys. Use only evidenced selectors. Missing business readback bindings "
        "are capability issues; retain the forbidden effects and required evidence without inventing an installed verifier.",
        "output_schema": schema.model_json_schema(), "complete_readings": readings, "selected_observations": observations,
        "clarification_scope": question_scope, "execution_context": execution_context,
        "coverage_obligations": coverage_obligations, "scoped_human_answers": answers,
        "pending_design_issues": pending_issues, "historical_execution_conditions": historical_conditions}


def parse_output(role, content):
    a.require(isinstance(content, str) and len(content) <= 120000, "AGENT_RESPONSE_INVALID")
    try:
        value = json.loads(content)
        parsed = (c.RequirementsOutput if role == "requirements" else DetailedDesign).model_validate(value)
    except (ValueError, TypeError):
        raise a.DeliveryError("AGENT_OUTPUT_SCHEMA_INVALID") from None
    keys = [row.key for row in (parsed.rules if role == "requirements" else parsed.cases)]
    a.require(len(keys) == len(set(keys)), "AGENT_OUTPUT_DUPLICATE_KEY")
    if role == "design":
        for case in parsed.cases:
            a.require(case.rule_version_ids == case.plan.rule_version_ids and case.preconditions == case.plan.preconditions
                and case.steps == case.plan.steps and case.expected == case.plan.expected, "CASE_PLAN_SEMANTIC_MISMATCH")
            plan = case.plan
            if "business_request" in plan.result_evidence:
                terminal_labels = [label for label in plan.result_evidence if label != "business_request"]
                # At draft creation only. The verifier still checks the original
                # scoped receipt for every action that declares this label.
                a.require(terminal_labels and plan.actions and all(
                    "business_request" in action.evidence_required for action in plan.actions
                ), "CASE_EVIDENCE_PHASE_MISMATCH", 422)
                plan.result_evidence = terminal_labels
    return parsed.model_dump(mode="json")


async def run(pid, sid, owner):
    from app.workflow_model import complete
    from app.design_issues import create_generated
    generation_input = await prepare(pid, sid, owner)
    async with db_session(fenced=False) as session:
        task, _ = await w.stage(session, pid, sid)
        role = task.role
    raw = await complete(pid, sid, owner, max_output_tokens=get_settings().delivery_generation_output_tokens,
                         generation_input=generation_input)
    parsed = parse_output(role, raw)
    async with db_session(fenced=False) as session:
        await w.lock_project(session, pid)
        task, _ = await w.stage(session, pid, sid)
        await create_generated(session, pid, task, parsed, owner)
        await w.finish(session, pid, sid, owner, parsed)


async def responses(session, pid, sid):
    await w.stage(session, pid, sid)
    calls = await session.scalars(select(WorkflowModelCall).where(
        WorkflowModelCall.stage_id == sid, WorkflowModelCall.response_id.is_not(None),
    ).order_by(WorkflowModelCall.response_created_at, WorkflowModelCall.response_id))
    return [{"id": call.response_id, "call_id": call.id, "attempt_owner": call.owner[:8], "state": call.state,
        "sha256": call.response_sha256, "raw": call.response_payload, "context_id": call.context_id} for call in calls]
