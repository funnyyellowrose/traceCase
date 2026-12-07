"""Read-only actionable readiness; never creates a plan or grants authorization."""
from datetime import UTC, datetime
from typing import Literal

from pydantic import Field
from sqlalchemy import select

from app import product_assets as a
from app.models import Environment, ExecutionTarget, Project, DesignIssue


class PreflightInput(a.Input):
    version_ids: list[str] = Field(min_length=1, max_length=100)
    environment_id: int
    target_role: str
    purpose: Literal["design", "execution"] = "design"
    target_id: str | None = None
    observation_ids: list[str] = Field(default_factory=list, max_length=100)


async def check(session, pid, body):
    from app.execution_admission import closure, reasons, CAPABILITIES
    from app.execution_targets import load, refresh
    from app.test_design import case_plan
    environment = await session.get(Environment, body.environment_id)
    a.require(environment is not None and environment.project_id == pid, "ENVIRONMENT_OUTSIDE_PROJECT", 403)
    project = await session.get(Project, pid)
    rows = list(await session.scalars(select(ExecutionTarget).where(ExecutionTarget.project_id == pid,
        ExecutionTarget.environment_id == environment.id, ExecutionTarget.enabled == True)))
    if body.target_id:
        rows = [r for r in rows if r.id == body.target_id]
    a.require(len(rows) <= 1, "SELECT_EXACT_EXECUTION_TARGET", 422)
    target = adapter = None
    if rows:
        _, adapter, target = await load(session, pid, rows[0].id, check_authorization=False)
    entries = []

    def add(code, category, destination, version_id=None, blocking=True):
        item = {"code": code, "category": category, "destination": destination,
            "version_id": version_id, "blocking": blocking}
        if item not in entries:
            entries.append(item)

    try:
        await refresh(session, environment.id)
    except a.DeliveryError as exc:
        add(str(exc), "authorization", "execution", blocking=body.purpose == "execution")

    if body.target_role not in (project.roles or []):
        add("TARGET_ROLE_NOT_CONFIGURED", "configuration", "design")
    if target is None:
        add("EXECUTION_TARGET_NOT_BOUND", "capability", "execution", blocking=body.purpose == "execution")
    elif body.target_role not in target["secrets"]["roles"]:
        add("EXECUTION_ACCOUNT_NOT_CONFIGURED", "configuration", "execution")
    manifest = await closure(session, pid, body.version_ids)
    for capture_id in body.observation_ids:
        try:
            from app import workflows as w
            from app.models import SurveyCapture
            from app.survey import grant
            capture = await session.get(SurveyCapture, capture_id)
            a.require(capture is not None, "SURVEY_CAPTURE_NOT_FOUND", 404)
            task, _ = await w.stage(session, pid, capture.stage_id)
            envelope = w.envelope_for(task)
            await grant(session, envelope)
            a.require(capture.sha256 == a.digest(capture.payload), "SURVEY_EVIDENCE_CHANGED")
            a.require(envelope.environment_id == body.environment_id and envelope.target_role == body.target_role,
                "SELECTOR_OBSERVATION_SCOPE_MISMATCH")
            a.require({ref.version_id for ref in envelope.input_versions} <= {v["version_id"] for v in manifest},
                "OBSERVATION_INPUT_SCOPE_MISMATCH")
        except a.DeliveryError as exc:
            add(str(exc), "page_entry", "survey")
    for item in await reasons(session, pid, manifest):
        conditional = item["code"] == "UNRESOLVED_EXECUTION_CONDITION"
        add(item["code"], "capability" if conditional else "review", "design" if conditional else "assets",
            item.get("version_id"), blocking=not conditional or body.purpose == "execution")
    for issue in await session.scalars(select(DesignIssue).where(DesignIssue.project_id == pid, DesignIssue.state == "open")):
        if set(issue.scope["impact_versions"]) & {v["version_id"] for v in manifest}:
            add("UNRESOLVED_BUSINESS_ISSUE" if issue.kind == "business" else "UNRESOLVED_EXECUTION_CONDITION",
                issue.kind, "design", blocking=issue.kind == "business" or body.purpose == "execution")
    for vid in body.version_ids:
        value, asset = await a.version(session, pid, vid)
        a.require(asset.kind == ("rule" if body.purpose == "design" else "case"), "PREFLIGHT_INPUT_KIND_INVALID", 422)
        if body.purpose != "execution":
            continue
        try:
            case = case_plan(value.content)
            if case.target_role != body.target_role:
                add("CASE_TARGET_ROLE_MISMATCH", "configuration", "design", vid)
            if case.schema_version == "functional-case-v2" and not getattr(adapter, "supports_case_v2", False):
                add("CASE_V2_TARGET_NOT_SUPPORTED", "capability", "execution", vid)
            if case.page_collections and target and target["adapter"] != "order.v3":
                add("PAGE_COLLECTION_NOT_INSTALLED", "capability", "execution", vid)
            if case.schema_version == "functional-case-v2" and adapter:
                allowed = adapter.design_bindings.get("actions", [])
                if any(action.approved_input.get("action") not in allowed for action in case.actions):
                    add("ACTION_BINDING_NOT_INSTALLED", "capability", "design", vid)
            for need in case.capabilities:
                if (need.kind, need.name, need.version) not in CAPABILITIES:
                    add("EXECUTION_CAPABILITY_UNAVAILABLE", "capability", "execution", vid)
            if target:
                # Use the same authorization implementation as preparation/runtime.
                from app.execution_targets import authorize_case
                try:
                    await load(session, pid, target["id"])
                    await authorize_case(session, pid, target, vid, case.target_role)
                except a.DeliveryError as exc:
                    add(str(exc), "authorization", "execution", vid)
        except a.DeliveryError as exc:
            add(str(exc), "contract", "design", vid)
    return {"ready": not any(e["blocking"] for e in entries), "purpose": body.purpose, "entries": entries,
        "environment_id": environment.id, "target_role": body.target_role,
        "target": {"id": target["id"], "adapter": target["adapter"], "build_id": target["build_id"]} if target else None,
        "checked_at": datetime.now(UTC).isoformat(), "authorization_granted": False,
        "remaining_checks": ["frozen_plan", "actual_build", "initial_state", "bindings", "queue_capacity", "shared_budget"]}
