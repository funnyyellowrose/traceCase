"""B01: append-only content, exact source dependencies, and human review facts."""
from __future__ import annotations

import hashlib
import json
from datetime import UTC
from typing import Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update

from app.models import (KnowledgeDocument, ProductAsset, ProductDependency, ProductReview,
                        ProductVersion, Project, RequirementDraft, TestCase)


class DeliveryError(ValueError):
    def __init__(self, code, status=409):
        super().__init__(code)
        self.status = status


def require(condition, code, status=409):
    if not condition:
        raise DeliveryError(code, status)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def identity():
    return uuid.uuid4().hex


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class AssetInput(Input):
    kind: Literal["source", "rule", "case", "baseline"]
    title: str = Field(min_length=1, max_length=300)
    content: dict
    dependencies: list[str] = Field(default_factory=list, max_length=200)


class RevisionInput(Input):
    expected_revision: int = Field(ge=1)
    title: str = Field(min_length=1, max_length=300)
    content: dict
    dependencies: list[str] = Field(default_factory=list, max_length=200)


class ReviewInput(Input):
    expected_revision: int = Field(ge=1)
    purpose: Literal["source_review", "rule_confirmation", "case_review", "baseline_review"]
    decision: Literal["approved", "rejected"]
    reason: str = Field(min_length=1, max_length=4000)
    request_key: str = Field(min_length=8, max_length=100)
    coverage_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


async def version(session, pid, vid):
    row = (await session.execute(select(ProductVersion, ProductAsset)
        .join(ProductAsset, ProductAsset.id == ProductVersion.asset_id)
        .where(ProductVersion.id == vid, ProductAsset.project_id == pid))).first()
    require(row is not None, "VERSION_NOT_FOUND_IN_PROJECT", 404)
    return row


async def references(session, pid, ids, *, current=False):
    require(len(ids) == len(set(ids)), "DUPLICATE_VERSION_REFERENCE", 422)
    result = []
    for vid in ids:
        value, asset = await version(session, pid, vid)
        if current:
            from app.lifecycle import active
            await active(session, pid, "asset", asset.id)
            require(asset.revision == value.number, "INPUT_VERSION_SUPERSEDED")
        result.append((value, asset))
    return result


async def dependencies(session, vid):
    return list(await session.scalars(select(ProductDependency.source_version_id)
                                     .where(ProductDependency.version_id == vid).order_by(ProductDependency.source_version_id)))


async def lock_scope(session, pid):
    changed = await session.execute(update(Project).where(Project.id == pid).values(id=Project.id))
    require(changed.rowcount == 1, "PROJECT_NOT_FOUND", 404)


async def append_version(session, asset, title, content, dependency_ids, actor, *, expected,
                         origin="human_draft", source=None):
    await lock_scope(session, asset.project_id)
    if expected:
        from app.lifecycle import active
        await active(session, asset.project_id, "asset", asset.id)
    require(len(json.dumps(content, ensure_ascii=False)) <= 120_000, "CONTENT_TOO_LARGE", 413)
    if asset.kind == "rule":
        from app.semantic_coverage import obligations
        obligations(content)
    refs = await references(session, asset.project_id, dependency_ids)
    require(all(parent.id != asset.id for _, parent in refs), "SELF_DEPENDENCY", 422)
    allowed = {"source": set(), "rule": {"source"}, "case": {"rule", "source"},
               "baseline": {"source", "rule", "case"}}
    require(all(parent.kind in allowed[asset.kind] for _, parent in refs), "DEPENDENCY_KIND_INVALID", 422)
    if origin != "legacy_import" and asset.kind != "source":
        require(bool(refs), "FORMAL_SOURCE_REFERENCE_REQUIRED", 422)
    changed = await session.execute(update(ProductAsset).where(ProductAsset.id == asset.id,
        ProductAsset.revision == expected).values(revision=expected + 1).execution_options(synchronize_session=False))
    require(changed.rowcount == 1, "ASSET_REVISION_CONFLICT")
    payload = {"kind": asset.kind, "title": title, "content": content,
               "dependencies": sorted(dependency_ids),
               "source_sha256": hashlib.sha256(source).hexdigest() if source is not None else None}
    row = ProductVersion(id=identity(), asset_id=asset.id, number=expected + 1, title=title,
                         content=content, source=source, sha256=digest(payload), origin=origin, created_by=actor)
    session.add(row)
    await session.flush()
    for parent in sorted(dependency_ids):
        session.add(ProductDependency(version_id=row.id, source_version_id=parent))
    asset.revision = expected + 1
    await session.flush()
    if expected > 0:
        old_id = await session.scalar(select(ProductVersion.id).where(ProductVersion.asset_id == asset.id, ProductVersion.number == expected))
        from app.execution_admission import changed
        await changed(session, asset, old_id, row.id, actor)
        await session.flush()
    return row


async def create(session, pid, body, actor, *, legacy_key=None, source=None, origin="human_draft"):
    await lock_scope(session, pid)
    asset = ProductAsset(id=identity(), project_id=pid, kind=body.kind, revision=0, legacy_key=legacy_key)
    session.add(asset)
    await session.flush()
    value = await append_version(session, asset, body.title, body.content, body.dependencies, actor,
                                 expected=0, source=source, origin=origin)
    return asset, value


async def latest_review(session, vid):
    return await session.scalar(select(ProductReview).where(ProductReview.version_id == vid)
                                .order_by(ProductReview.created_at.desc(), ProductReview.id.desc()).limit(1))


async def review(session, pid, vid, body, actor):
    await lock_scope(session, pid)
    fingerprint = digest({"pid": pid, "version": vid, "body": body.model_dump(exclude={"request_key"}, exclude_none=True), "actor": actor})
    existing = await session.scalar(select(ProductReview).where(ProductReview.request_key == body.request_key))
    if existing:
        require(existing.request_sha256 == fingerprint, "IDEMPOTENCY_KEY_REUSED")
        return existing, True
    value, asset = await version(session, pid, vid)
    from app.lifecycle import active
    await active(session, pid, "asset", asset.id)
    purposes = {"source": "source_review", "rule": "rule_confirmation", "case": "case_review", "baseline": "baseline_review"}
    require(body.purpose == purposes[asset.kind], "REVIEW_PURPOSE_MISMATCH", 422)
    require(asset.revision == body.expected_revision == value.number, "REVIEW_VERSION_SUPERSEDED")
    # The write lock serializes review with revision creation even on SQLite.
    changed = await session.execute(update(ProductAsset).where(ProductAsset.id == asset.id,
        ProductAsset.revision == body.expected_revision).values(revision=ProductAsset.revision))
    require(changed.rowcount == 1, "REVIEW_VERSION_SUPERSEDED")
    existing = await session.scalar(select(ProductReview).where(ProductReview.request_key == body.request_key))
    if existing:
        require(existing.request_sha256 == fingerprint, "IDEMPOTENCY_KEY_REUSED")
        return existing, True
    require(await latest_review(session, vid) is None, "VERSION_ALREADY_REVIEWED")
    if body.decision == "approved" and asset.kind in {"rule", "case", "baseline"}:
        from app.design_issues import guard_review
        await guard_review(session, pid, value, asset)
        from app.test_design import FUNCTIONAL_SCHEMAS
        if asset.kind == "case" and value.content.get("schema_version") in FUNCTIONAL_SCHEMAS:
            from app.test_design import case_plan
            plan = case_plan(value.content)
            require(set(plan.rule_version_ids) <= set(await dependencies(session, vid)), "CASE_RULE_DEPENDENCIES_MISMATCH", 422)
            for rule_id in plan.rule_version_ids:
                _, rule_asset = await version(session, pid, rule_id)
                require(rule_asset.kind == "rule", "CASE_REQUIRES_CONFIRMED_RULE", 422)
        refs = await references(session, pid, await dependencies(session, vid), current=True)
        require(bool(refs), "IMPORTED_VERSION_NEEDS_SOURCE_REVIEW")
        if asset.kind == "case":
            require(any(parent.kind == "rule" for _, parent in refs), "CASE_REQUIRES_CONFIRMED_RULE")
        pending, checked = list(refs), set()
        while pending:
            parent_version, parent = pending.pop()
            if parent_version.id in checked:
                continue
            checked.add(parent_version.id)
            if parent.kind in {"rule", "case"}:
                decision = await latest_review(session, parent_version.id)
                require(decision is not None and decision.decision == "approved", "DEPENDENCY_NOT_APPROVED")
            pending.extend(await references(session, pid, await dependencies(session, parent_version.id), current=True))
    coverage_payload = coverage_sha256 = None
    if body.decision == "approved" and asset.kind == "case" and value.content.get("schema_version") == "functional-case-v2":
        from app.semantic_coverage import snapshot
        coverage_payload = await snapshot(session, pid, value)
        coverage_sha256 = digest(coverage_payload)
        require(body.coverage_sha256 is not None, "COVERAGE_REVIEW_DIGEST_REQUIRED", 422)
        require(body.coverage_sha256 == coverage_sha256, "COVERAGE_REVIEW_DIGEST_CHANGED", 409)
    row = ProductReview(id=identity(), version_id=vid, purpose=body.purpose, decision=body.decision,
                        actor=actor, reason=body.reason, request_key=body.request_key, request_sha256=fingerprint,
                        coverage_payload=coverage_payload, coverage_sha256=coverage_sha256)
    session.add(row)
    await session.flush()
    return row, False


async def present(session, value, asset, *, include_content=True):
    reviewed = await latest_review(session, value.id)
    result = {"asset_id": asset.id, "version_id": value.id, "kind": asset.kind, "number": value.number,
              "current_revision": asset.revision, "is_current": value.number == asset.revision,
              "title": value.title, "sha256": value.sha256, "origin": value.origin,
              "created_by": value.created_by, "created_at": value.created_at.replace(tzinfo=UTC).isoformat(),
              "dependencies": await dependencies(session, value.id), "legacy_key": asset.legacy_key,
              "review": {"id": reviewed.id, "purpose": reviewed.purpose, "decision": reviewed.decision,
                         "actor": reviewed.actor, "reason": reviewed.reason} if reviewed else None,
              "executable": False, "execution_blocked_reason": "C06_EXECUTION_ADMISSION_NOT_DELIVERED"}
    if include_content:
        result["content"] = value.content
        result["has_original_file"] = value.source is not None
        if asset.kind == "case" and value.content.get("schema_version") == "functional-case-v2":
            from app.semantic_coverage import snapshot
            try:
                payload = await snapshot(session, asset.project_id, value)
                result["coverage_review"] = {"sha256": digest(payload), **payload}
            except DeliveryError as exc:
                result["coverage_review"] = {"error": str(exc)}
    if asset.kind in {"rule", "case", "baseline"}:
        from app.execution_admission import closure, reasons
        blockers = await reasons(session, asset.project_id, await closure(session, asset.project_id, [value.id]))
        result["validity"] = {"status": "needs_review" if blockers else "reviewed_current", "reasons": blockers}
        result["execution_blocked_reason"] = "EXECUTION_RUNTIME_NOT_DELIVERED"
    return result


async def backfill(session, pid):
    require(await session.get(Project, pid) is not None, "PROJECT_NOT_FOUND", 404)
    await session.execute(update(Project).where(Project.id == pid).values(id=Project.id))
    imported = []
    for model, prefix, kind in ((KnowledgeDocument, "knowledge_document", "source"),
                                 (RequirementDraft, "requirement_draft", "source"), (TestCase, "test_case", "case")):
        rows = list(await session.scalars(select(model).where(model.project_id == pid).order_by(model.id)))
        for old in rows:
            key = f"{prefix}:{old.id}"
            if await session.scalar(select(ProductAsset.id).where(ProductAsset.project_id == pid, ProductAsset.legacy_key == key)):
                continue
            if model is KnowledgeDocument:
                title, content, source = old.title, {"filename": old.filename, "legacy_version": old.version,
                    "legacy_sha256": old.sha256, "review_status": "unknown"}, old.source
            elif model is RequirementDraft:
                title, content, source = old.scope[:300], {"legacy_content": old.content,
                    "legacy_review": old.review, "legacy_status": old.status, "review_status": "needs_review"}, None
            else:
                title = old.name
                content = {column.name: getattr(old, column.name) for column in model.__table__.columns
                           if column.name not in {"id", "project_id", "created_at", "updated_at"}}
                content["review_status"] = "source_unknown"
                source = None
            asset, value = await create(session, pid, AssetInput(kind=kind, title=title, content=content),
                                        "system:legacy-import", legacy_key=key, source=source, origin="legacy_import")
            imported.append({"asset_id": asset.id, "version_id": value.id, "legacy_key": key})
    return imported
