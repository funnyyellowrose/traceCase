"""D05 deterministic verification of trusted captures, independent of Agent claims.

Only application collectors call this module. Hashes detect drift; they do not
authenticate arbitrary HTTP/model evidence. No evidence ingestion route exists.
"""
import asyncio
from datetime import UTC, datetime
from typing import Literal

from pydantic import Field
from sqlalchemy import select

from app import product_assets as a
from app.models import PlanCheck, WorkflowTodo
from app.test_design import FunctionalCase

VERSION = "delivery-verification-v1"
TRUSTED = {"browser", "business"}


class Scope(a.Input):
    plan_id: str
    case_version_id: str
    task_id: str
    attempt: int = Field(ge=1)
    object_id: str
    build_id: str
    data_generation: int = Field(ge=1)


class Evidence(a.Input):
    id: str = Field(min_length=1, max_length=100)
    scope: Scope
    case_sha256: str
    source: Literal["browser", "business", "preparation", "model", "intent"]
    phase: Literal["initial", "action", "result", "supplement"]
    sequence: int = Field(ge=0)
    captured_at: datetime
    labels: list[str] = Field(max_length=100)
    content: dict
    sha256: str


def capture(scope, case, *, source, phase, sequence, labels, content):
    """Trusted collector helper; never expose as a user-supplied evidence API."""
    payload = dict(id=a.identity(), scope=scope.model_dump(), case_sha256=a.digest(case.model_dump()),
        source=source, phase=phase, sequence=sequence, captured_at=datetime.now(UTC), labels=labels, content=content)
    record = Evidence(**payload, sha256="")
    record.sha256 = a.digest(record.model_dump(mode="json", exclude={"sha256"}))
    return record


def evaluate(case: FunctionalCase, scope: Scope, evidence: list[Evidence]):
    missing, checks = [], []
    def result(status, reason):
        return {"version": VERSION, "status": status, "reason": reason,
            "missing_evidence": sorted(set(missing)), "assertions": checks,
            "evidence_ids": [e.id for e in evidence], "scope": scope.model_dump(),
            "case_sha256": a.digest(case.model_dump()), "automatic_supplement": False}

    if len(evidence) > 500 or len({e.id for e in evidence}) != len(evidence):
        return result("insufficient_evidence", "EVIDENCE_SET_INVALID")
    for e in evidence:
        if (e.scope != scope or e.case_sha256 != a.digest(case.model_dump())
                or e.captured_at.tzinfo is None
                or e.sha256 != a.digest(e.model_dump(mode="json", exclude={"sha256"}))):
            return result("insufficient_evidence", "EVIDENCE_SCOPE_OR_INTEGRITY_INVALID")
        observations = e.content.get("assertions", {})
        if not isinstance(observations, dict) or any(not isinstance(v, dict) for v in observations.values()):
            return result("insufficient_evidence", "EVIDENCE_PAYLOAD_INVALID")
    usable = [e for e in evidence if e.source in TRUSTED and e.phase != "supplement"]
    initial = [e for e in usable if e.phase == "initial"]
    actions = [e for e in usable if e.phase == "action"]
    terminal = [e for e in usable if e.phase == "result"]
    if any(e.content.get("forbidden_effects") == case.forbidden_effects and e.content.get("verified") is False for e in terminal):
        return result("assertion_failed", "FORBIDDEN_SIDE_EFFECT_OBSERVED")

    # Deterministic failures may stop the test before subsequent writes. Unknown
    # or conflicting observations cannot be promoted by a model explanation.
    for assertion in case.assertions:
        if assertion.type == "structured":
            from app.structured_assertions import evaluate as compare_evidence
            checks.append(compare_evidence(assertion, usable))
            continue
        observations = []
        for e in terminal:
            observation = e.content.get("assertions", {}).get(assertion.id)
            if observation is None:
                continue
            expected_source = "business" if assertion.type == "business_field" else "browser"
            if (e.source != expected_source or not set(assertion.evidence) <= set(e.labels)
                    or observation.get("parameters_sha256") != a.digest(assertion.parameters.model_dump())
                    or observation.get("available") is not True):
                continue
            actual = observation.get("actual")
            observations.append(type(actual) is type(assertion.expected) and actual == assertion.expected)
        status = "unknown" if not observations else "conflict" if len(set(observations)) > 1 else "passed" if observations[0] else "failed"
        checks.append({"id": assertion.id, "status": status})
    statuses = {c["status"] for c in checks}
    if "conflict" in statuses:
        return result("insufficient_evidence", "EVIDENCE_CONFLICT")
    if "failed" in statuses:
        return result("assertion_failed", "DETERMINISTIC_ASSERTION_FAILED")
    if "unknown" in statuses:
        missing.extend(c["id"] for c in checks if c["status"] == "unknown")

    for label in case.initial_evidence:
        if not any(label in e.labels and e.content.get("verified") is True for e in initial):
            missing.append("initial:" + label)
    for requirement in case.actions:
        from app.redaction import redact
        matches = [e for e in actions if e.content.get("action_id") == requirement.id
            and e.content.get("outcome") == "observed"
            and e.content.get("identity") == case.target_role
            and (a.digest(e.content.get("input")) == a.digest(requirement.approved_input)
                or requirement.approved_input.get("action") in {"login", "logout"}
                and e.content.get("input_sha256") == a.digest(requirement.approved_input)
                and a.digest(e.content.get("input")) == a.digest(redact(requirement.approved_input)))
            and (case.schema_version == "functional-case-v1" or e.content.get("channel") == requirement.channel)
            and e.content.get("branch") in requirement.allowed_branches
            and (not requirement.allowed_object_ids or scope.object_id in requirement.allowed_object_ids
                or "$object" in requirement.allowed_object_ids and any(v.type == "object_id" and v.variable == "object_id" for v in case.data.values()))
            and set(requirement.evidence_required) <= set(e.labels)
            and any(i.sequence < e.sequence and i.captured_at <= e.captured_at for i in initial)
            and any(t.sequence > e.sequence and t.captured_at >= e.captured_at for t in terminal)]
        if not matches:
            missing.append("action:" + requirement.id)
    for label in case.result_evidence:
        if not any(label in e.labels for e in terminal):
            missing.append("result:" + label)
    if not terminal:
        missing.append("terminal")
    if not any(e.content.get("preconditions") == case.preconditions
            and e.content.get("authentication") == case.authentication.model_dump()
            and e.content.get("verified") is True for e in initial):
        missing.append("initial:preconditions_and_authentication")
    if not any(e.content.get("forbidden_effects") == case.forbidden_effects
            and e.content.get("verified") is True for e in terminal):
        missing.append("result:forbidden_effects")
    if missing:
        return result("insufficient_evidence", "REQUIRED_EVIDENCE_MISSING")
    return result("passed", "INITIAL_ACTION_AND_RESULT_VERIFIED")


async def collect_page(page, scope, case, *, sequence, labels):
    """Read frozen selectors only; a missing/nonunique selector is unknown."""
    values = {}
    async with asyncio.timeout(15):
        for assertion in case.assertions:
            if assertion.type in {"business_field", "structured"}:
                continue
            value = {"parameters_sha256": a.digest(assertion.parameters.model_dump()), "available": False}
            try:
                if assertion.type == "url":
                    actual = page.url
                else:
                    locator = page.locator(assertion.parameters.selector)
                    count = await locator.count()
                    if assertion.type == "element_exists":
                        actual = count > 0
                    else:
                        if count != 1:
                            raise ValueError("selector_not_unique")
                        actual = await locator.inner_text(timeout=2000)
                        a.require(len(actual) <= 4000, "PAGE_ASSERTION_TOO_LARGE")
                value.update(available=True, actual=actual)
            except Exception:
                value["reason"] = "PAGE_ASSERTION_UNAVAILABLE"
            values[assertion.id] = value
    return capture(scope, case, source="browser", phase="result", sequence=sequence,
        labels=labels, content={"url": page.url, "assertions": values})


async def append(session, pid, scope, evidence, request_key, *, owner, actor="system:verification"):
    """Append a revision and an actionable todo; callers retain transaction ownership.

    This records evidence verification, never grants execution authorization.
    D04 must perform C06 admission independently before any operation.
    """
    from app import execution_admission as admission, workflows as w
    await a.lock_scope(session, pid)
    plan = await admission.load(session, pid, scope.plan_id)
    task, flow = await w.stage(session, pid, scope.task_id)
    w.owned(task, owner)
    envelope = await w.validate_inputs(session, task, pid)
    a.require(task.role == "verification" and task.mode == "verify" and task.attempt == scope.attempt,
        "VERIFICATION_TASK_OR_ATTEMPT_INVALID")
    a.require(scope.build_id == plan.payload["declared_build"], "VERIFICATION_BUILD_MISMATCH")
    selected = [c for c in plan.payload["cases"] if c["version_id"] == scope.case_version_id]
    a.require(len(selected) == 1, "VERIFICATION_CASE_NOT_IN_PLAN")
    a.require(scope.case_version_id in {v.version_id for v in envelope.input_versions},
        "VERIFICATION_CASE_OUTSIDE_TASK")
    case = FunctionalCase.model_validate(selected[0]["semantics"])
    fingerprint = a.digest({"scope": scope.model_dump(), "evidence": [e.model_dump(mode="json") for e in evidence]})
    for old in await session.scalars(select(PlanCheck).where(PlanCheck.plan_id == plan.id)):
        if old.payload.get("verification_request_key") == request_key:
            a.require(old.payload.get("fingerprint") == fingerprint, "IDEMPOTENCY_KEY_REUSED")
            return old
    report = evaluate(case, scope, evidence)
    payload = {"phase": "verification", "verification_request_key": request_key, "fingerprint": fingerprint,
        "actor": actor, "report": report, "evidence": [e.model_dump(mode="json") for e in evidence],
        "execution_enabled": False}
    row = PlanCheck(id=a.identity(), plan_id=plan.id, payload=payload, sha256=a.digest(payload))
    session.add(row)
    if report["status"] == "insufficient_evidence":
        session.add(WorkflowTodo(id=a.identity(), stage_id=task.id, kind="evidence", state="open", revision=1,
            question=report["reason"] + ": " + ", ".join(report["missing_evidence"]),
            input_versions=task.contract["input_versions"], impact_versions=[scope.case_version_id],
            candidates=[row.id], request_key="verification:" + row.id, request_sha256=fingerprint))
    w.event(session, flow, "verification_recorded", actor, {"check_id": row.id, "report": report}, task)
    await session.flush()
    return row
