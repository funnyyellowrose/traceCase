"""One version/approval/capability barrier for execution, retests and regression."""
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import inspect
from pathlib import Path
from typing import Literal

from pydantic import Field
from sqlalchemy import select

from app import product_assets as a
from app.agent_contracts import Limits
from app.config import get_settings
from app.db import db_session
from app.models import ChangeImpact, ExecutionPlan, PlanCheck, ProductAsset, ProductVersion, Environment, Project
from app.test_design import case_plan


@dataclass(frozen=True)
class Capability:
    kind: str
    name: str
    version: str
    handler: object
    configuration: dict
    input_schema: dict
    output_schema: dict

    def snapshot(self):
        path = inspect.getsourcefile(self.handler)
        a.require(path is not None and Path(path).is_file(), "CAPABILITY_IMPLEMENTATION_UNRESOLVABLE")
        return {"kind": self.kind, "name": self.name, "version": self.version,
            "implementation_sha256": a.digest({"file_sha256": hashlib.sha256(Path(path).read_bytes()).hexdigest(),
                "module": self.handler.__module__, "symbol": self.handler.__qualname__}),
            "configuration_sha256": a.digest(self.configuration),
            "input_schema": self.input_schema, "output_schema": self.output_schema}


# Implementations are registered by application modules, never by a browser or model payload.
CAPABILITIES: dict[tuple[str, str, str], Capability] = {}


def legacy_guard(entry):
    a.require(not get_settings().enable_delivery_workflow, "UNIFIED_ADMISSION_REQUIRED", 423)


class PlanInput(a.Input):
    baseline_version_id: str
    case_version_ids: list[str] = Field(min_length=1, max_length=100000)
    environment_id: int
    target_role: str = Field(min_length=1, max_length=60)
    declared_build: str = Field(min_length=1, max_length=200)
    allow_historical: bool = False
    historical_reason: str | None = Field(default=None, max_length=2000)
    entry: Literal["manual", "suite", "rerun", "recovery", "integration"] = "manual"
    limits: Limits
    request_key: str = Field(min_length=8, max_length=100)


def runtime_identity():
    modules = ("execution_admission.py", "test_design.py", "agent_contracts.py", "workflow_context.py",
        "execution_runtime.py", "execution_targets.py", "execution_preparation.py", "delivery_verification.py",
        "execution_operation.py", "regression_scripts.py", "delivery_browser.py", "delivery_observation.py", "execution_recovery.py", "execution_dag.py", "design_runtime.py",
        "defect_lifecycle.py", "regression.py", "case_semantics.py", "semantic_coverage.py", "structured_assertions.py", "competition_verification.py", "verification_explanation.py", "page_collections.py", "target_accounts.py", "selector_provenance.py", "survey.py", "workflow_model.py")
    from app.pi_runtime_identity import identity
    return {**{name: hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest() for name in modules},
            "agent_runtime": identity()}


async def changed(session, asset, old_id, new_id, actor):
    from app.design_issues import descendants
    affected = await descendants(session, [old_id])
    unknown = list(await session.scalars(select(ProductVersion.id).join(ProductAsset, ProductAsset.id == ProductVersion.asset_id)
        .where(ProductAsset.project_id == asset.project_id, ProductAsset.kind == "case", ProductAsset.legacy_key.is_not(None))))
    payload = {"asset_id": asset.id, "old_version_id": old_id, "new_version_id": new_id, "actor": actor,
        "affected_versions": sorted(affected - {old_id}), "conservative_unknown_versions": sorted(unknown),
        "barrier": "same_transaction_as_asset_head", "status": "needs_review"}
    session.add(ChangeImpact(id=a.identity(), project_id=asset.project_id, payload=payload, sha256=a.digest(payload)))


async def closure(session, pid, ids):
    found, pending = {}, list(ids)
    while pending:
        vid = pending.pop()
        if vid not in found:
            value, asset = await a.version(session, pid, vid)
            deps = await a.dependencies(session, vid)
            review = await a.latest_review(session, vid)
            found[vid] = {"version_id": vid, "asset_id": asset.id, "sha256": value.sha256, "kind": asset.kind,
                "number": value.number, "dependencies": deps, "review_id": review.id if review else None,
                "review_decision": review.decision if review else None}
            pending.extend(deps)
    return [found[k] for k in sorted(found)]


async def reasons(session, pid, manifest, *, historical=False):
    from app.lifecycle import active
    from app.design_issues import guard_review
    errors = []
    for ref in manifest:
        value, asset = await a.version(session, pid, ref["version_id"])
        if value.sha256 != ref["sha256"]:
            errors.append({"code": "FROZEN_VERSION_CHANGED", "version_id": value.id})
        if not historical and value.number != asset.revision:
            errors.append({"code": "BASIS_SUPERSEDED", "version_id": value.id})
        if not historical and asset.kind == "case":
            from app.regression import policy
            decision = await policy(session, pid, value.id)
            if decision and decision.payload["input"]["action"] in {"retire", "replace"}:
                errors.append({"code": "CASE_RETIRED_OR_REPLACED", "version_id": value.id})
        if not historical and asset.kind == "baseline" and value.content.get("schema_version") == "regression-set-v1":
            from app.regression import rules
            if {v.id for v, _ in await rules(session, pid)} != {r["version_id"] for r in value.content["coverage"]["rule_scope"]}:
                errors.append({"code": "RULE_SCOPE_CHANGED", "version_id": value.id})
        try:
            await active(session, pid, "asset", asset.id)
            await guard_review(session, pid, value, asset, business_only=False)
            provenance = value.content.get("provenance", {})
            if asset.kind == "case" and provenance.get("stage_id"):
                from app.selector_provenance import validate
                await validate(session, pid, case_plan(value.content), provenance["stage_id"])
        except a.DeliveryError as exc:
            errors.append({"code": str(exc), "version_id": value.id})
        review = await a.latest_review(session, value.id)
        if asset.kind in {"rule", "case", "baseline"} and (review is None or review.decision != "approved" or review.id != ref["review_id"]):
            errors.append({"code": "FROZEN_REVIEW_MISSING_OR_CHANGED", "version_id": value.id})
    return errors


async def create(session, pid, body, actor):
    await a.lock_scope(session, pid)
    from app.execution_targets import refresh
    await refresh(session, body.environment_id)
    fingerprint = a.digest({"pid": pid, "body": body.model_dump(mode="json"), "actor": actor})
    old = await session.scalar(select(ExecutionPlan).where(ExecutionPlan.request_key == body.request_key))
    if old:
        a.require(old.fingerprint == fingerprint, "IDEMPOTENCY_KEY_REUSED")
        return old
    a.require(not body.allow_historical or body.historical_reason and body.historical_reason.strip(), "HISTORICAL_BASELINE_REASON_REQUIRED", 422)
    a.require(len(body.case_version_ids) == len(set(body.case_version_ids)), "DUPLICATE_PLAN_CASE", 422)
    from app.config import get_settings
    if get_settings().enable_delivery_queue:
        from app.workflow_queue import limits
        from app.models import WorkflowQueueGate
        gate = await session.get(WorkflowQueueGate, 1)
        if gate:
            a.require(len(body.case_version_ids) <= limits(gate.configuration)["batch_limit"], "PLAN_BATCH_LIMIT", 422)
    environment, project = await session.get(Environment, body.environment_id), await session.get(Project, pid)
    a.require(environment is not None and environment.project_id == pid and environment.base_url, "ENVIRONMENT_OUTSIDE_PROJECT", 403)
    a.require(body.target_role in project.roles, "TARGET_ROLE_NOT_CONFIGURED", 422)
    baseline, baseline_asset = await a.version(session, pid, body.baseline_version_id)
    a.require(baseline_asset.kind == "baseline", "PLAN_REQUIRES_BASELINE", 422)
    baseline_scope = {v["version_id"] for v in await closure(session, pid, [baseline.id])}
    a.require(set(body.case_version_ids) <= baseline_scope, "CASE_NOT_IN_BASELINE", 403)
    manifest = await closure(session, pid, [baseline.id, *body.case_version_ids])
    errors = await reasons(session, pid, manifest, historical=body.allow_historical)
    node_roles = {}
    for vid in body.case_version_ids:
        value, _ = await a.version(session, pid, vid)
        try:
            declared = case_plan(value.content)
            if declared.flow:
                for node in declared.flow.nodes:
                    if node.case_version_id:
                        a.require(node.case_version_id in body.case_version_ids, "FLOW_CASE_NOT_IN_PLAN")
                        a.require(node.case_version_id not in node_roles or node_roles[node.case_version_id] == node.role,
                            "FLOW_CASE_ROLE_CONFLICT")
                        node_roles[node.case_version_id] = node.role
        except (a.DeliveryError, ValueError) as exc:
            errors.append({"code": str(exc), "version_id": vid})
    plans, needs = [], []
    for vid in body.case_version_ids:
        value, asset = await a.version(session, pid, vid)
        a.require(asset.kind == "case", "PLAN_INPUT_NOT_CASE", 422)
        try:
            plan = case_plan(value.content)
            provenance = value.content.get("provenance", {})
            if provenance.get("stage_id"):
                from app.selector_provenance import validate
                await validate(session, pid, plan, provenance["stage_id"], environment_id=environment.id,
                    target_role=plan.target_role)
            if plan.schema_version == "functional-case-v2":
                target_caps = [cap for cap in CAPABILITIES.values() if cap.kind == "execution"
                    and cap.configuration.get("origin") == environment.base_url.rstrip("/")]
                from app.site_adapters import installed
                a.require(any(getattr(installed().get(cap.configuration.get("adapter")), "supports_case_v2", False)
                    for cap in target_caps), "CASE_V2_TARGET_NOT_SUPPORTED")
                a.require(any(all(action.approved_input.get("action") in getattr(
                    installed().get(cap.configuration.get("adapter")), "design_bindings", {}).get("actions", [])
                    for action in plan.actions) for cap in target_caps), "ACTION_BINDING_NOT_INSTALLED")
            a.require(set(plan.rule_version_ids) <= set(await a.dependencies(session, vid)), "CASE_RULE_DEPENDENCIES_MISMATCH")
            a.require(plan.target_role == body.target_role or node_roles.get(vid) == plan.target_role, "CASE_TARGET_ROLE_MISMATCH")
            if plan.flow:
                a.require(all(n.role in project.roles for n in plan.flow.nodes), "FLOW_ROLE_NOT_CONFIGURED")
            plans.append({"version_id": vid, "semantics": plan.model_dump(mode="json")})
            needs.extend(need.model_dump() for need in plan.capabilities)
        except (a.DeliveryError, ValueError) as exc:
            errors.append({"code": str(exc) if isinstance(exc, a.DeliveryError) else "CASE_SCHEMA_INVALID", "version_id": vid})
    build = baseline.content.get("build_capability")
    if isinstance(build, dict) and set(build) == {"name", "version"}:
        needs.append({"kind": "build", **build})
    else:
        errors.append({"code": "BUILD_VERIFIER_NOT_DECLARED"})
    if baseline.content.get("target_build") != body.declared_build:
        errors.append({"code": "BASELINE_TARGET_BUILD_MISMATCH"})
    capabilities = []
    for key in sorted({(n["kind"], n["name"], n["version"]) for n in needs}):
        cap = CAPABILITIES.get(key)
        if cap is None:
            capabilities.append({"kind": key[0], "name": key[1], "version": key[2], "installed": False})
            errors.append({"code": "EXECUTION_CAPABILITY_UNAVAILABLE", "capability": list(key)})
        else:
            capabilities.append({**cap.snapshot(), "installed": True})
    from app.workflow_context import model_identity, POLICY_VERSION
    payload = {"protocol": "frozen-execution-plan-v1", "project_id": pid, "entry": body.entry,
        "baseline_version_id": baseline.id, "case_version_ids": body.case_version_ids, "versions": manifest,
        "historical": body.allow_historical, "historical_reason": body.historical_reason,
        "environment": {"id": environment.id, "base_url": environment.base_url, "target_role": body.target_role},
        "declared_build": body.declared_build, "actual_build_at_creation": {"status": "unknown"},
        "cases": plans, "capabilities": capabilities, "runtime": runtime_identity(),
        "model": await model_identity(), "context_policy": POLICY_VERSION, "skills": [], "mcp": [],
        "limits": body.limits.model_dump(mode="json"), "created_by": actor, "creation_blockers": errors}
    row = ExecutionPlan(id=a.identity(), project_id=pid, payload=payload, sha256=a.digest(payload),
        request_key=body.request_key, fingerprint=fingerprint)
    session.add(row)
    await session.flush()
    check = {"entry": body.entry, "phase": "submit", "status": "blocked" if errors else "awaiting_build_check",
        "reasons": errors, "actual_build": {"status": "unknown"}, "actor": actor}
    session.add(PlanCheck(id=a.identity(), plan_id=row.id, payload=check, sha256=a.digest(check)))
    await session.flush()
    return row


async def load(session, pid, plan_id):
    row = await session.get(ExecutionPlan, plan_id)
    a.require(row is not None and row.project_id == pid, "PLAN_NOT_IN_PROJECT", 404)
    a.require(row.sha256 == a.digest(row.payload), "FROZEN_PLAN_CHANGED")
    return row


async def check(pid, plan_id, actor, *, phase="start"):
    a.require(phase in {"start", "recover", "capability_call"}, "PLAN_CHECK_PHASE_INVALID", 422)
    async with db_session(fenced=False) as session:
        plan = await load(session, pid, plan_id)
        frozen = plan.payload
        preflight = await current_reasons(session, pid, frozen)
    actual = {"status": "unknown"}
    for cap in frozen["capabilities"]:
        key = cap["kind"], cap["name"], cap["version"]
        installed = CAPABILITIES.get(key)
        if not preflight and key[0] == "build" and cap["installed"] and installed and {**installed.snapshot(), "installed": True} == cap:
            import asyncio
            try:
                async with asyncio.timeout(10):
                    result = await installed.handler(frozen["environment"])
                a.require(isinstance(result, dict) and set(result) == {"build_id"} and isinstance(result["build_id"], str), "BUILD_RESPONSE_INVALID")
                actual = {"status": "verified", "build_id": result["build_id"], "observed_at": datetime.now(UTC).isoformat()}
            except Exception:
                actual = {"status": "unavailable"}
    async with db_session(fenced=False) as session:
        await a.lock_scope(session, pid)
        row = await load(session, pid, plan_id)
        errors = await current_reasons(session, pid, frozen)
        if actual["status"] != "verified":
            errors.append({"code": "ACTUAL_TARGET_BUILD_UNKNOWN"})
        elif actual["build_id"] != frozen["declared_build"]:
            errors.append({"code": "ACTUAL_TARGET_BUILD_MISMATCH"})
        # Append a new decision; never replace the frozen inputs or an earlier decision.
        payload = {"entry": frozen["entry"], "phase": phase, "status": "blocked" if errors else "ready_for_execution",
            "reasons": errors, "actual_build": actual, "actor": actor, "execution_enabled": False}
        record = PlanCheck(id=a.identity(), plan_id=row.id, payload=payload, sha256=a.digest(payload))
        session.add(record)
        await session.flush()
        return {"id": record.id, **payload}


async def current_reasons(session, pid, frozen):
    from app.execution_targets import refresh
    await refresh(session, frozen["environment"]["id"])
    errors = await reasons(session, pid, frozen["versions"], historical=frozen["historical"])
    errors.extend(frozen["creation_blockers"])
    if runtime_identity() != frozen["runtime"]:
        errors.append({"code": "EXECUTION_RUNTIME_CHANGED"})
    if Limits.model_validate(frozen["limits"]).deadline <= datetime.now(UTC):
        errors.append({"code": "PLAN_DEADLINE_EXCEEDED"})
    from app.workflow_context import model_identity
    if await model_identity() != frozen["model"]:
        errors.append({"code": "MODEL_CONFIGURATION_CHANGED"})
    environment = await session.get(Environment, frozen["environment"]["id"])
    project = await session.get(Project, pid)
    if (environment is None or environment.project_id != pid or environment.base_url != frozen["environment"]["base_url"]
            or project is None or frozen["environment"]["target_role"] not in project.roles):
        errors.append({"code": "EXECUTION_ENVIRONMENT_CHANGED"})
    for cap in frozen["capabilities"]:
        installed = CAPABILITIES.get((cap["kind"], cap["name"], cap["version"]))
        if not cap["installed"] or installed is None or {**installed.snapshot(), "installed": True} != cap:
            errors.append({"code": "FROZEN_CAPABILITY_CHANGED_OR_MISSING", "name": cap["name"]})
    return errors


async def present(session, row):
    checks = list(await session.scalars(select(PlanCheck).where(PlanCheck.plan_id == row.id).order_by(PlanCheck.created_at, PlanCheck.id)))
    admission_checks = [r for r in checks if r.payload.get("phase") not in {"verification", "competition"}]
    return {"id": row.id, "sha256": row.sha256, "payload": row.payload, "execution_enabled": False,
        "checks": [{"id": r.id, "sha256": r.sha256, **r.payload} for r in admission_checks],
        "verifications": [{"id": r.id, "sha256": r.sha256, **r.payload} for r in checks if r.payload.get("phase") == "verification"],
        "competitions": [{"id": r.id, "sha256": r.sha256, **r.payload} for r in checks if r.payload.get("phase") == "competition"],
        "status": admission_checks[-1].payload["status"] if admission_checks else "blocked"}
