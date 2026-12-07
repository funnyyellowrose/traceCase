"""Scoped design-to-analysis questions; human answers never imply rule approval."""
from typing import Literal
from datetime import UTC, datetime

from pydantic import Field
from sqlalchemy import select

from app import product_assets as a, workflows as w
from app.models import DesignIssue, ProductDependency, DraftPublication


class IssueInput(a.Input):
    question: str = Field(min_length=1, max_length=4000)
    kind: Literal["business", "capability", "page_entry"]
    impact_versions: list[str] = Field(min_length=1, max_length=200)
    candidate_keys: list[str] = Field(default_factory=list, max_length=200)
    candidates: list[str] = Field(default_factory=list, max_length=20)
    request_key: str = Field(min_length=8, max_length=100)


class AnswerInput(a.Input):
    expected_revision: int = Field(ge=1)
    answer: str = Field(min_length=1, max_length=8000)
    resolution: Literal["record_answer", "revise_rule", "confirm_existing_rule", "condition_resolved"]
    rule_version_id: str | None = None
    revised_text: str | None = Field(default=None, min_length=1, max_length=8000)
    request_key: str = Field(min_length=8, max_length=100)


class ClassificationInput(a.Input):
    expected_revision: int = Field(ge=1)
    question_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    kind: Literal["capability", "page_entry"]
    reason: str = Field(min_length=8, max_length=4000)


async def classify_legacy(session, pid, iid, body, actor):
    await w.lock_project(session, pid)
    issue = await session.get(DesignIssue, iid)
    a.require(issue is not None and issue.project_id == pid, "DESIGN_ISSUE_NOT_IN_PROJECT", 404)
    a.require(issue.state == "open" and issue.revision == body.expected_revision, "ISSUE_REVISION_CONFLICT")
    a.require(a.digest(issue.question) == body.question_sha256, "ISSUE_QUESTION_CHANGED")
    task, flow = await w.stage(session, pid, issue.stage_id)
    questions = ((task.output or {}).get("content") or {}).get("questions", [])
    prefix = f"question:{task.id}:{task.attempt}:"
    a.require(issue.kind == "business" and issue.request_key.startswith(prefix)
        and issue.question in questions, "ONLY_LEGACY_UNTYPED_ISSUE_CAN_BE_CLASSIFIED", 422)
    history = [*issue.scope.get("classification_history", []), {"from": issue.kind, "to": body.kind,
        "question_sha256": body.question_sha256, "actor": actor, "reason": body.reason,
        "at": datetime.now(UTC).isoformat()}]
    issue.kind = body.kind
    issue.scope = {**issue.scope, "route": "capability_review" if body.kind == "capability" else "survey_review",
        "classification_history": history}
    issue.revision += 1
    w.event(session, flow, "legacy_issue_classified", actor, {"issue_id": iid, "classification": history[-1],
        "state": "open", "rule_approval": False}, task)
    await session.flush()
    return issue


async def clarification_scope(session, envelope):
    from app.workflow_context import scope
    readable = await scope(session, envelope)
    mapping = {vid: set() for vid in readable}
    for root in envelope.input_versions:
        pending, seen = [root.version_id], set()
        while pending:
            vid = pending.pop()
            if vid in seen:
                continue
            seen.add(vid)
            a.require(vid in readable, "CLARIFICATION_SCOPE_OUTSIDE_TASK", 403)
            mapping[vid].add(root.version_id)
            pending.extend(await a.dependencies(session, vid))
    return {vid: sorted(roots) for vid, roots in sorted(mapping.items())}


async def create(session, pid, sid, body, actor, *, owner=None):
    await w.lock_project(session, pid)
    task, flow = await w.stage(session, pid, sid)
    envelope = await w.validate_inputs(session, task, pid)
    if owner:
        w.owned(task, owner)
    a.require(task.role in {"requirements", "design"}, "ISSUE_ROLE_NOT_SUPPORTED", 403)
    fingerprint = a.digest({"stage": sid, "body": body.model_dump(), "actor": actor})
    old = await session.scalar(select(DesignIssue).where(DesignIssue.request_key == body.request_key))
    if old:
        a.require(old.fingerprint == fingerprint, "IDEMPOTENCY_KEY_REUSED")
        return old
    mapping = await clarification_scope(session, envelope)
    a.require(set(body.impact_versions) <= mapping.keys(), "CLARIFICATION_SCOPE_OUTSIDE_TASK", 403)
    # Reading an ancestor permits a question, never editing that ancestor or its other dependents.
    impacts = sorted({root for vid in body.impact_versions for root in mapping[vid]})
    sources, pending = set(), list(body.impact_versions)
    seen = set()
    while pending:
        vid = pending.pop()
        if vid in seen:
            continue
        seen.add(vid)
        value, asset = await a.version(session, pid, vid)
        if asset.kind == "source":
            sources.add(vid)
        pending.extend(await a.dependencies(session, value.id))
    scope = {"input_versions": [v.model_dump() for v in envelope.input_versions], "impact_versions": impacts,
        "requested_impact_versions": sorted(body.impact_versions),
        "source_version_ids": sorted(sources), "candidate_keys": body.candidate_keys, "candidates": body.candidates,
        "route": "requirements_review" if body.kind == "business" else "capability_review" if body.kind == "capability" else "survey_review"}
    issue = DesignIssue(id=a.identity(), project_id=pid, stage_id=sid, question=body.question, kind=body.kind,
        scope=scope, state="open", revision=1, request_key=body.request_key, fingerprint=fingerprint)
    session.add(issue)
    await session.flush()
    w.event(session, flow, "design_issue_created", actor, {"issue_id": issue.id, "scope": scope, "kind": body.kind}, task)
    return issue


async def create_generated(session, pid, task, output, owner):
    from app.agent_contracts import ScopedQuestion
    keys = {item["key"] for item in output.get("rules", output.get("cases", []))}
    for index, item in enumerate(output.get("issues", [])):
        parsed = ScopedQuestion.model_validate(item)
        a.require(set(parsed.candidate_keys) <= keys, "ISSUE_CANDIDATE_KEY_INVALID")
        await create(session, pid, task.id, IssueInput(**parsed.model_dump(),
            request_key=f"issue:{task.id}:{task.attempt}:{index}"), "system:generation", owner=owner)
    for index, text in enumerate(output["questions"]):
        await create(session, pid, task.id, IssueInput(question=text, kind="business",
            impact_versions=[r["version_id"] for r in task.contract["input_versions"]], candidate_keys=sorted(keys),
            request_key=f"question:{task.id}:{task.attempt}:{index}"), "system:generation", owner=owner)


async def descendants(session, ids):
    found, pending = set(ids), list(ids)
    while pending:
        vid = pending.pop()
        for child in await session.scalars(select(ProductDependency.version_id).where(ProductDependency.source_version_id == vid)):
            if child not in found:
                found.add(child)
                pending.append(child)
    return found


async def relevant_open(session, pid, versions, *, stage_id=None, candidate_key=None, business_only=False):
    found = []
    for issue in await session.scalars(select(DesignIssue).where(DesignIssue.project_id == pid, DesignIssue.state == "open")):
        if business_only and issue.kind != "business":
            continue
        if not set(issue.scope["impact_versions"]) & set(versions):
            continue
        if stage_id == issue.stage_id and candidate_key and issue.scope["candidate_keys"] and candidate_key not in issue.scope["candidate_keys"]:
            continue
        found.append(issue)
    return found


async def answer(session, pid, iid, body, actor):
    await w.lock_project(session, pid)
    issue = await session.get(DesignIssue, iid)
    a.require(issue is not None and issue.project_id == pid, "DESIGN_ISSUE_NOT_IN_PROJECT", 404)
    fingerprint = a.digest({"issue": iid, "body": body.model_dump(), "actor": actor})
    if issue.answer:
        a.require(issue.answer["fingerprint"] == fingerprint, "ISSUE_ALREADY_ANSWERED")
        return issue
    a.require(issue.state == "open" and issue.revision == body.expected_revision, "ISSUE_REVISION_CONFLICT")
    await a.references(session, pid, [v["version_id"] for v in issue.scope["input_versions"]], current=True)
    result = {"text": body.answer, "actor": actor, "fingerprint": fingerprint, "rule_approval": False,
        "resolution": body.resolution, "new_rule_version_id": None, "revised_case_versions": []}
    if body.resolution == "revise_rule":
        a.require(issue.kind == "business" and body.rule_version_id in issue.scope["impact_versions"] and body.revised_text,
                  "ISSUE_RULE_REVISION_SCOPE_INVALID", 422)
        old, asset = await a.version(session, pid, body.rule_version_id)
        a.require(asset.kind == "rule", "ISSUE_EXPECTS_RULE_VERSION", 422)
        newer = await a.append_version(session, asset, old.title,
            {**old.content, "text": body.revised_text, "clarification_id": iid, "human_answer": body.answer},
            await a.dependencies(session, old.id), actor, expected=old.number)
        result["new_rule_version_id"] = newer.id
        affected = await descendants(session, [old.id])
        for vid in sorted(affected - {old.id}):
            case, case_asset = await a.version(session, pid, vid)
            if case_asset.kind != "case" or case.number != case_asset.revision:
                continue
            deps = await a.dependencies(session, vid)
            if old.id not in deps:
                continue
            content = dict(case.content)
            content["requires_semantic_review"] = True
            content["clarification_ids"] = list(dict.fromkeys([*content.get("clarification_ids", []), iid]))
            if isinstance(content.get("rule_version_ids"), list):
                content["rule_version_ids"] = [newer.id if ref == old.id else ref for ref in content["rule_version_ids"]]
            revised = await a.append_version(session, case_asset, case.title, content,
                [newer.id if ref == old.id else ref for ref in deps], actor, expected=case.number, origin="clarification_rebase")
            result["revised_case_versions"].append(revised.id)
    elif body.resolution == "confirm_existing_rule":
        a.require(issue.kind == "business" and body.rule_version_id in issue.scope["impact_versions"], "ISSUE_RULE_REVISION_SCOPE_INVALID", 422)
        value, asset = await a.version(session, pid, body.rule_version_id)
        approval = await a.latest_review(session, value.id)
        a.require(asset.kind == "rule" and approval is not None and approval.decision == "approved",
                  "EXISTING_RULE_MUST_BE_APPROVED", 422)
        a.require(body.revised_text is None, "NO_SEMANTIC_CHANGE_EXPECTED", 422)
        result["confirmed_existing_rule_version_id"] = value.id
    elif body.resolution == "condition_resolved":
        a.require(issue.kind != "business", "BUSINESS_REQUIRES_EXPLICIT_RULE_REVIEW", 422)
    else:
        refs = await a.references(session, pid, issue.scope["impact_versions"])
        a.require(issue.kind == "business" and all(asset.kind == "source" for _, asset in refs),
            "DESIGN_BUSINESS_ISSUE_NEEDS_RULE_REVISION", 422)
    issue.answer, issue.state, issue.revision = result, "answered", issue.revision + 1
    task, flow = await w.stage(session, pid, issue.stage_id)
    w.event(session, flow, "design_issue_answered", actor, {"issue_id": iid, **result}, task)
    return issue


async def guard_review(session, pid, value, asset, *, business_only=True):
    if asset.kind not in {"rule", "case", "baseline"}:
        return
    pending, scope = [value.id], set()
    while pending:
        vid = pending.pop()
        if vid not in scope:
            scope.add(vid)
            pending.extend(await a.dependencies(session, vid))
    related_assets = {(await a.version(session, pid, vid))[1].id for vid in scope}
    issues = await relevant_open(session, pid, scope, business_only=business_only)
    publications = list(await session.scalars(select(DraftPublication))) if issues else []
    for issue in issues:
        origins = [item["candidate_key"] for publication in publications if publication.stage_id == issue.stage_id
            for item in publication.payload["items"] if item["asset_id"] in related_assets]
        if issue.scope["candidate_keys"] and origins and not set(origins) & set(issue.scope["candidate_keys"]):
            continue
        a.require(False, "UNRESOLVED_BUSINESS_ISSUE" if issue.kind == "business" else "UNRESOLVED_EXECUTION_CONDITION")
    a.require(not value.content.get("requires_semantic_review"), "CASE_SEMANTIC_REVIEW_REQUIRED")


def present(issue):
    return {"id": issue.id, "stage_id": issue.stage_id, "question": issue.question, "kind": issue.kind,
        "scope": issue.scope, "state": issue.state, "revision": issue.revision, "answer": issue.answer}
