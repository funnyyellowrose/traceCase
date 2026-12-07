"""Human defect decisions and retests bound to immutable D-stage observations."""
from datetime import UTC, datetime
from typing import Literal

from pydantic import Field
from sqlalchemy import select

from app import product_assets as a, execution_admission as gate, execution_runtime as runtime
from app.config import get_settings
from app.models import (DeliveryDecision, DefectRetest, Issue, IssueComment,
    ExecutionNode, ExecutionBinding, PlanCheck, WorkflowStage, WorkflowAction)


class CandidateInput(a.Input):
    check_id: str
    title: str = Field(min_length=1, max_length=400)
    description: str = Field(default="", max_length=8000)
    request_key: str = Field(min_length=8, max_length=100)


class DecisionInput(a.Input):
    expected_revision: int = Field(ge=1)
    action: Literal["classify", "fix", "close", "reopen"]
    classification: Literal["product", "case", "environment_data", "agent", "pending"] | None = None
    reason: str = Field(min_length=1, max_length=4000)
    fixed_build: str | None = Field(default=None, min_length=1, max_length=200)
    retest_id: str | None = None
    request_key: str = Field(min_length=8, max_length=100)


class RetestInput(a.Input):
    expected_revision: int = Field(ge=1)
    plan_id: str
    case_version_id: str
    target_id: str
    build_id: str = Field(min_length=1, max_length=200)
    object_id: str | None = None
    namespace: str | None = None
    reason: str = Field(min_length=1, max_length=4000)
    request_key: str = Field(min_length=8, max_length=100)


class StartInput(a.Input):
    expected_revision: int = Field(ge=1)
    request_key: str = Field(min_length=8, max_length=100)


def human(actor):
    a.require(actor.startswith("user:") or actor == "local:human", "HUMAN_DECISION_REQUIRED", 403)


async def prior(session, pid, subject, body, actor):
    fingerprint = a.digest({"project_id": pid, "subject": subject, "body": body.model_dump(mode="json"), "actor": actor})
    old = await session.scalar(select(DeliveryDecision).where(DeliveryDecision.request_key == body.request_key))
    if old:
        a.require(old.project_id == pid and old.subject == subject and old.fingerprint == fingerprint, "IDEMPOTENCY_KEY_REUSED")
        a.require(old.sha256 == a.digest(old.payload), "DECISION_CHANGED")
    return old, fingerprint


async def record(session, pid, subject, body, actor, fingerprint, **result):
    payload = {"input": body.model_dump(mode="json"), "actor": actor, "at": datetime.now(UTC).isoformat(), **result}
    row = DeliveryDecision(id=a.identity(), project_id=pid, subject=subject, payload=payload,
        sha256=a.digest(payload), request_key=body.request_key, fingerprint=fingerprint)
    session.add(row)
    await session.flush()
    return row


async def load(session, pid, iid):
    issue = await session.get(Issue, iid)
    a.require(issue is not None and issue.defect_revision is not None and issue.project_id == pid,
        "DEFECT_NOT_IN_PROJECT", 404)
    a.require(a.digest(issue.defect_source) == issue.defect_source_sha256, "DEFECT_PROVENANCE_CHANGED")
    return issue


async def checked_report(session, pid, check_id):
    check = await session.get(PlanCheck, check_id)
    a.require(check is not None and check.sha256 == a.digest(check.payload)
        and check.payload.get("phase") == "verification", "VERIFICATION_CHECK_REQUIRED", 422)
    sid = check.payload["verifier_stage_id"]
    work = await runtime.get_work(session, sid)
    a.require(work is not None and work.work_project_id == pid and work.work_plan_id == check.plan_id
        and work.work_sha256 == a.digest(work.work_descriptor), "CHECK_OUTSIDE_PROJECT", 403)
    plan = await gate.load(session, pid, check.plan_id)
    selected = next(c for c in plan.payload["cases"] if c["version_id"] == work.work_case_version_id)
    report = check.payload["report"]
    scope = runtime.Scope.model_validate(report["scope"])
    a.require(scope.plan_id == plan.id and scope.task_id == sid and scope.case_version_id == work.work_case_version_id
        and scope.object_id == work.work_descriptor["object_id"] and scope.build_id == plan.payload["declared_build"],
        "REPORT_SCOPE_MISMATCH")
    evidence = await runtime.records(session, pid, check.payload["evidence_ids"])
    from app.delivery_verification import evaluate
    a.require(all(e.scope == scope and e.sha256 == a.digest(e.model_dump(mode="json", exclude={"sha256"}))
        and e.case_sha256 == report["case_sha256"] for e in evidence), "REPORT_EVIDENCE_MISMATCH")
    # Historical verdicts retain the collector/kernel frozen by their own plan.
    # Recompute only with the identical kernel; later code must not rewrite history.
    if plan.payload["runtime"]["delivery_verification.py"] == gate.runtime_identity()["delivery_verification.py"]:
        a.require(evaluate(runtime.w_case(selected["semantics"]), scope, evidence) == report, "REPORT_EVIDENCE_MISMATCH")
    return check, work, plan, report


async def candidate(session, pid, body, actor):
    a.require(get_settings().delivery_defect_mutations_enabled, "DEFECT_MUTATIONS_DISABLED", 423)
    await a.lock_scope(session, pid)
    old, fingerprint = await prior(session, pid, "candidate:" + body.check_id, body, actor)
    if old:
        return await load(session, pid, old.payload["issue_id"])
    check, work, plan, report = await checked_report(session, pid, body.check_id)
    a.require(report["status"] in {"assertion_failed", "insufficient_evidence"}, "ONLY_FAILED_OR_INSUFFICIENT_REPORTS")
    source = {"check_id": check.id, "check_sha256": check.sha256, "stage_id": work.id,
        "case_version_id": work.work_case_version_id, "plan_id": plan.id, "plan_sha256": plan.sha256,
        "baseline_version_id": plan.payload["baseline_version_id"], "declared_build": plan.payload["declared_build"],
        "expected": next(c for c in plan.payload["cases"] if c["version_id"] == work.work_case_version_id),
        "versions": plan.payload["versions"], "runtime": plan.payload["runtime"], "model": plan.payload["model"],
        "report": report, "evidence_ids": check.payload["evidence_ids"],
        "technical_only": True}
    issue = Issue(project_id=pid, title=body.title, description=body.description, status="open", created_by=actor,
        defect_source=source, defect_source_sha256=a.digest(source), defect_revision=1,
        defect_classification="pending", defect_state="candidate")
    session.add(issue)
    await session.flush()
    await record(session, pid, "candidate:" + body.check_id, body, actor, fingerprint, issue_id=issue.id)
    return issue


async def decide(session, pid, iid, body, actor):
    a.require(get_settings().delivery_defect_mutations_enabled, "DEFECT_MUTATIONS_DISABLED", 423)
    human(actor)
    await a.lock_scope(session, pid)
    issue = await load(session, pid, iid)
    old, fingerprint = await prior(session, pid, f"defect:{iid}", body, actor)
    if old:
        return issue
    a.require(issue.defect_revision == body.expected_revision, "DEFECT_REVISION_CONFLICT")
    a.require(body.reason.strip(), "DECISION_REASON_REQUIRED", 422)
    if body.action == "classify":
        a.require(body.classification is not None and body.fixed_build is None and body.retest_id is None,
            "CLASSIFICATION_REQUIRED", 422)
        a.require(issue.defect_state != "closed", "REOPEN_BEFORE_RECLASSIFICATION")
        if body.classification == "product":
            a.require(issue.defect_source["report"]["status"] == "assertion_failed" and issue.defect_source["evidence_ids"],
                "TRUSTED_FAILURE_REQUIRED_FOR_PRODUCT_CLASSIFICATION")
        issue.defect_classification, issue.defect_fixed_build = body.classification, None
        issue.defect_state = "candidate" if body.classification == "pending" else "confirmed"
    elif body.action == "fix":
        a.require(issue.defect_classification != "pending" and issue.defect_state in {"confirmed", "reopened", "awaiting_retest"}
            and body.fixed_build and body.classification is None and body.retest_id is None, "CLASSIFY_BEFORE_FIX")
        issue.defect_fixed_build, issue.defect_state = body.fixed_build, "awaiting_retest"
    elif body.action == "close":
        a.require(issue.defect_state == "awaiting_retest" and issue.defect_fixed_build and body.retest_id
            and body.classification is None and body.fixed_build is None, "RETEST_REQUIRED_FOR_CLOSURE")
        retest = await retest_load(session, pid, body.retest_id)
        a.require(retest.issue_id == iid and retest.build_id == issue.defect_fixed_build, "RETEST_FIX_BUILD_MISMATCH")
        fix_decisions = list(await session.scalars(select(DeliveryDecision).where(DeliveryDecision.project_id == pid,
            DeliveryDecision.subject == f"defect:{iid}").order_by(DeliveryDecision.created_at.desc())))
        latest_fix = next(d for d in fix_decisions if d.payload["input"].get("action") == "fix")
        from app.workflows import utc
        a.require(utc(retest.created_at) >= utc(latest_fix.created_at), "RETEST_PREDATES_FIX_REGISTRATION")
        result = await retest_result(session, retest)
        a.require(result["status"] == "passed", "COMPLETE_PASS_REQUIRED_FOR_CLOSURE")
        # A stale basis may be viewed as history, never used to confirm a current fix.
        plan = await gate.load(session, pid, retest.plan_id)
        a.require(not plan.payload["historical"] and not await gate.reasons(session, pid, plan.payload["versions"]),
            "RETEST_BASIS_SUPERSEDED_REVIEW_REQUIRED")
        a.require(plan.payload["runtime"] == gate.runtime_identity(), "RETEST_RUNTIME_CHANGED_REVIEW_REQUIRED")
        issue.defect_state = "closed"
    else:
        a.require(issue.defect_state in {"closed", "awaiting_retest", "confirmed"} and body.classification is None
            and body.fixed_build is None, "DEFECT_CANNOT_REOPEN")
        if body.retest_id:
            retest = await retest_load(session, pid, body.retest_id)
            a.require(retest.issue_id == iid, "RETEST_OUTSIDE_DEFECT")
            result = await retest_result(session, retest)
            a.require(result["status"] == "assertion_failed", "FAILED_RETEST_REQUIRED")
        issue.defect_state = "reopened"
    issue.defect_revision += 1
    await session.flush()
    issue.status = {"candidate": "open", "confirmed": "in_progress", "awaiting_retest": "fixed",
        "closed": "closed", "reopened": "open"}[issue.defect_state]
    await record(session, pid, f"defect:{iid}", body, actor, fingerprint, revision=issue.defect_revision,
        state=issue.defect_state, classification=issue.defect_classification, fixed_build=issue.defect_fixed_build)
    return issue


async def retest_load(session, pid, rid):
    row = await session.get(DefectRetest, rid)
    a.require(row is not None and row.project_id == pid, "RETEST_NOT_IN_PROJECT", 404)
    return row


async def retest_create(session, pid, iid, body, actor):
    from app import execution_preparation as preparation
    human(actor)
    a.require(get_settings().delivery_retest_enabled, "RETEST_DISPATCH_DISABLED", 423)
    a.require(body.reason.strip(), "DECISION_REASON_REQUIRED", 422)
    await a.lock_scope(session, pid)
    issue = await load(session, pid, iid)
    old = await session.scalar(select(DefectRetest).where(DefectRetest.request_key == body.request_key))
    fingerprint = a.digest({"project": pid, "issue": iid, "body": body.model_dump(), "actor": actor})
    if old:
        a.require(old.fingerprint == fingerprint and old.project_id == pid, "IDEMPOTENCY_KEY_REUSED")
        return old
    a.require(issue.defect_revision == body.expected_revision, "DEFECT_REVISION_CONFLICT")
    a.require(issue.defect_state in {"confirmed", "awaiting_retest", "reopened"} and issue.defect_classification != "pending",
        "DEFECT_MUST_BE_CLASSIFIED")
    plan = await gate.load(session, pid, body.plan_id)
    a.require(not plan.payload["historical"] and plan.payload["declared_build"] == body.build_id,
        "RETEST_REQUIRES_EXPLICIT_CURRENT_BUILD")
    a.require(not await gate.current_reasons(session, pid, plan.payload), "RETEST_PLAN_NOT_ADMISSIBLE")
    original, original_asset = await a.version(session, pid, issue.defect_source["case_version_id"])
    newer, newer_asset = await a.version(session, pid, body.case_version_id)
    from app.regression import is_replacement
    a.require(newer_asset.id == original_asset.id or await is_replacement(session, pid, original.id, newer.id),
        "RETEST_CASE_NOT_REVIEWED_REPLACEMENT")
    a.require(body.object_id != issue.defect_source["report"]["scope"]["object_id"]
        and (not body.namespace or body.namespace != (await runtime.get_work(session, issue.defect_source["stage_id"])).work_descriptor["namespace"]),
        "RETEST_REQUIRES_INDEPENDENT_DATA")
    binding = await preparation.create(session, pid, plan.id, preparation.BindingInput(target_id=body.target_id,
        case_version_id=newer.id, object_id=body.object_id, namespace=body.namespace,
        request_key="retest-binding:" + a.digest(body.request_key)), actor)
    row = DefectRetest(id=a.identity(), issue_id=iid, project_id=pid, plan_id=plan.id,
        case_version_id=newer.id, build_id=body.build_id, binding_id=binding.id, revision=1,
        request_key=body.request_key, fingerprint=fingerprint)
    session.add(row)
    await session.flush()
    _, audit_fingerprint = await prior(session, pid, f"defect:{iid}", body, actor)
    await record(session, pid, f"defect:{iid}", body, actor, audit_fingerprint, retest_id=row.id, event="retest_created")
    return row


async def retest_start(session, pid, rid, body, actor):
    from app import execution_dag as dag
    human(actor)
    a.require(get_settings().delivery_retest_enabled, "RETEST_DISPATCH_DISABLED", 423)
    await a.lock_scope(session, pid)
    row = await retest_load(session, pid, rid)
    old, fingerprint = await prior(session, pid, "retest:" + rid, body, actor)
    if old:
        return row
    a.require(row.revision == body.expected_revision and row.flow_id is None, "RETEST_ALREADY_STARTED_OR_REVISION_CONFLICT")
    issue = await load(session, pid, row.issue_id)
    a.require(issue.defect_state in {"confirmed", "reopened", "awaiting_retest"} and issue.defect_classification != "pending",
        "DEFECT_NOT_OPEN_FOR_RETEST")
    flow = await dag.create_single(session, pid, row.plan_id, dag.SingleInput(binding_id=row.binding_id,
        request_key="retest-flow:" + a.digest(body.request_key)), actor)
    row.flow_id, row.revision = flow.id, row.revision + 1
    await record(session, pid, "retest:" + rid, body, actor, fingerprint, flow_id=flow.id, revision=row.revision)
    return row


async def retest_result(session, row):
    binding = await session.get(ExecutionBinding, row.binding_id)
    base = {"binding_state": binding.state, "namespace": binding.namespace, "object_id": binding.object_id}
    if not row.flow_id:
        return {**base, "status": "preparing" if binding.state == "intent" else "ready" if binding.state == "ready" else "blocked"}
    node = await session.scalar(select(ExecutionNode).where(ExecutionNode.flow_id == row.flow_id, ExecutionNode.key == "case"))
    if not node or not node.stage_id:
        return {**base, "status": "queued", "reason": node.reason if node else None}
    task = await session.get(WorkflowStage, node.stage_id)
    checks = list(await session.scalars(select(PlanCheck).where(PlanCheck.plan_id == row.plan_id).order_by(PlanCheck.created_at.desc())))
    check = next((c for c in checks if c.payload.get("phase") == "verification"
        and c.payload.get("verifier_stage_id") == task.id and c.payload["report"]["scope"]["attempt"] == task.attempt), None)
    if not check:
        return {**base, "status": task.state, "stage_id": task.id, "reason": task.reason}
    _, work, _, report = await checked_report(session, row.project_id, check.id)
    a.require(work.work_case_version_id == row.case_version_id and work.work_descriptor["object_id"] == binding.object_id
        and work.work_descriptor["namespace"] == binding.namespace and report["scope"]["build_id"] == row.build_id,
        "RETEST_RESULT_BINDING_MISMATCH")
    status = report["status"]
    if status == "passed":
        from app.execution_recovery import require_stopped
        try:
            await require_stopped(session, task)
            a.require(task.state == "completed" and node.state == "completed" and node.evidence_sealed,
                "RETEST_NOT_SEALED")
            protected = await session.scalar(select(WorkflowAction.id).where(WorkflowAction.stage_id == task.id,
                WorkflowAction.protected.is_(True)))
            a.require(not protected, "RETEST_UNKNOWN_WRITE_PROTECTED")
        except a.DeliveryError as exc:
            return {**base, "status": "needs_verification", "reason": str(exc), "stage_id": task.id}
    return {**base, "status": status, "check_id": check.id, "stage_id": task.id,
        "attempt": task.attempt, "report": report}


async def retest_present(session, row):
    return {"id": row.id, "issue_id": row.issue_id, "plan_id": row.plan_id, "case_version_id": row.case_version_id,
        "build_id": row.build_id, "binding_id": row.binding_id, "flow_id": row.flow_id, "revision": row.revision,
        "result": await retest_result(session, row)}


async def present(session, issue):
    decisions = list(await session.scalars(select(DeliveryDecision).where(DeliveryDecision.project_id == issue.project_id,
        DeliveryDecision.subject.in_([f"defect:{issue.id}", "candidate:" + issue.defect_source["check_id"]])).order_by(DeliveryDecision.created_at)))
    comments = list(await session.scalars(select(IssueComment).where(IssueComment.issue_id == issue.id).order_by(IssueComment.id)))
    retests = list(await session.scalars(select(DefectRetest).where(DefectRetest.issue_id == issue.id).order_by(DefectRetest.created_at)))
    return {"id": issue.id, "title": issue.title, "description": issue.description, "status": issue.status,
        "severity": issue.severity, "assignee_user_id": issue.assignee_user_id, "revision": issue.defect_revision,
        "classification": issue.defect_classification, "state": issue.defect_state, "fixed_build": issue.defect_fixed_build,
        "source": issue.defect_source, "history": [{"id": d.id, **d.payload} for d in decisions],
        "comments": [{"id": c.id, "body": c.body, "author": c.author} for c in comments],
        "retests": [await retest_present(session, r) for r in retests]}
