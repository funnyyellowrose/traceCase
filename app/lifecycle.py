"""Reversible project-scoped deletion and reference previews; F01 hard purge is unavailable."""
from datetime import UTC, datetime, timedelta
import os
from typing import Literal

from pydantic import Field
from sqlalchemy import select

from app.config import get_settings
from app.models import (RetentionRecord, ProductAsset, ProductVersion, ProductDependency, WorkflowStage, MaterialUpload,
                        MaterialParse, DeliveryServiceJob,
                        WorkflowInstance, WorkflowAction, KnowledgeDocument, TestCase, Run, RunResult, RunAttempt, Issue)
from app.product_assets import Input, identity, require, lock_scope

Kind = Literal["asset", "case", "document", "run", "artifact", "upload"]


class DeleteInput(Input):
    kind: Kind
    object_key: str = Field(min_length=1, max_length=1024)
    reason: str = Field(min_length=1, max_length=2000)
    expected_revision: int | None = Field(default=None, ge=0)


class RestoreInput(Input):
    expected_revision: int = Field(ge=1)


def utc(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


async def tombstone(session, pid, kind, key):
    return await session.scalar(select(RetentionRecord).where(RetentionRecord.project_id == pid,
        RetentionRecord.kind == kind, RetentionRecord.object_key == str(key)))


async def is_deleted(session, pid, kind, key):
    if not get_settings().enable_delivery_workflow:
        return False
    row = await tombstone(session, pid, kind, key)
    return row is not None and row.state == "deleted"


async def active(session, pid, kind, key):
    require(not await is_deleted(session, pid, kind, key), "OBJECT_IN_RECYCLE_BIN")


async def visible(session, pid, kind, rows):
    if not get_settings().enable_delivery_workflow:
        return rows
    deleted = set(await session.scalars(select(RetentionRecord.object_key).where(
        RetentionRecord.project_id == pid, RetentionRecord.kind == kind, RetentionRecord.state == "deleted")))
    return [row for row in rows if str(row.id) not in deleted]


def active_document_condition(document):
    if not get_settings().enable_delivery_workflow:
        return True
    return ~select(RetentionRecord.id).where(RetentionRecord.project_id == document.project_id,
        RetentionRecord.kind == "document", RetentionRecord.object_key == document.id,
        RetentionRecord.state == "deleted").exists()


async def target(session, pid, kind, key):
    if kind == "artifact":
        from app.artifacts import valid_key, safe_open
        try:
            valid_key(key)
            handle = safe_open(key)
            os.close(handle)
        except (ValueError, OSError):
            require(False, "ARTIFACT_UNAVAILABLE", 404)
        # Authorization comes from an existing result in this project, never path guessing.
        refs = await artifact_refs(session, pid, key)
        require(bool(refs), "ARTIFACT_NOT_REFERENCED_IN_PROJECT", 404)
        return key
    model = {"asset": ProductAsset, "case": TestCase, "document": KnowledgeDocument, "run": Run, "upload": MaterialUpload}.get(kind)
    require(model is not None, "RETENTION_KIND_INVALID", 422)
    if kind in {"case", "run"}:
        require(str(key).isascii() and str(key).isdigit() and len(str(key)) <= 18,
                "RETENTION_TARGET_NOT_FOUND", 404)
        lookup = int(key)
    else:
        lookup = key
    row = await session.get(model, lookup)
    require(row is not None and row.project_id == pid, "RETENTION_TARGET_NOT_FOUND", 404)
    if kind == "asset":
        value = await session.scalar(select(ProductVersion).where(ProductVersion.asset_id == row.id,
                                                                 ProductVersion.number == row.revision))
        return value.title
    return getattr(row, "name", getattr(row, "title", str(key)))


def artifact_values(row):
    values = [row.video_url, row.trace_url, (row.terminal_evidence or {}).get("screenshot_url")]
    values.extend(d.get("screenshot") for d in row.diagnostics or [] if isinstance(d, dict))
    return values


async def artifact_refs(session, pid, key):
    from app.artifacts import reference
    result = []
    results = list(await session.scalars(select(RunResult).join(Run, Run.id == RunResult.run_id).where(Run.project_id == pid)))
    attempts = list(await session.scalars(select(RunAttempt).join(RunResult, RunResult.id == RunAttempt.result_id)
        .join(Run, Run.id == RunResult.run_id).where(Run.project_id == pid)))
    for row in [*results, *attempts]:
        if any((ref := reference(value)) is not None and ref.key == key for value in artifact_values(row) if value):
            result.append({"kind": "attempt" if isinstance(row, RunAttempt) else "result", "id": row.id})
    return result


async def preview(session, pid, kind, key):
    title = await target(session, pid, kind, key)
    refs, protections = [], []
    if kind == "asset":
        versions = set(await session.scalars(select(ProductVersion.id).where(ProductVersion.asset_id == key)))
        children = list(await session.scalars(select(ProductDependency.version_id).where(ProductDependency.source_version_id.in_(versions))))
        refs.extend({"kind": "version", "id": child} for child in children)
        for stage in await session.scalars(select(WorkflowStage).join(WorkflowInstance).where(WorkflowInstance.project_id == pid)):
            if any(v["version_id"] in versions for v in stage.contract["input_versions"]):
                refs.append({"kind": "stage", "id": stage.id, "state": stage.state})
        if refs:
            protections.append("REFERENCED_HISTORY")
    if kind == "upload":
        parses = list(await session.scalars(select(MaterialParse).where(MaterialParse.upload_id == key)))
        refs.extend({"kind": "parse", "id": p.id} for p in parses)
        refs.extend({"kind": "publication", "id": p.publication_version_id} for p in parses
                    if p.publication_id is not None)
        refs.extend({"kind": "service_job", "id": j.id, "state": j.state} for j in await session.scalars(
            select(DeliveryServiceJob).where(DeliveryServiceJob.upload_id == key)))
        if refs:
            protections.append("REFERENCED_HISTORY")
    if kind in {"run", "case"}:
        field = RunResult.run_id if kind == "run" else RunResult.case_id
        results = list(await session.scalars(select(RunResult).where(field == int(key))))
        refs.extend({"kind": "result", "id": r.id} for r in results)
        if any(r.status != "passed" for r in results):
            protections.append("FAILED_OR_UNCERTAIN_EVIDENCE")
        issue_field = Issue.run_id if kind == "run" else Issue.case_id
        issues = list(await session.scalars(select(Issue).where(Issue.project_id == pid, issue_field == int(key), Issue.status != "closed")))
        if issues:
            protections.append("OPEN_DEFECT_EVIDENCE")
            refs.extend({"kind": "issue", "id": i.id} for i in issues)
        if kind == "run":
            run = await session.get(Run, int(key))
            if run.status in {"pending", "running"}:
                protections.append("ACTIVE_RUN")
    if kind == "artifact":
        refs = await artifact_refs(session, pid, key)
        protections.extend(["SHARED_OR_RETAINED_ARTIFACT", "EVIDENCE_REFERENCE_MUST_BE_RELEASED"])
    unknown = await session.scalar(select(WorkflowAction.id).join(WorkflowStage).join(WorkflowInstance)
        .where(WorkflowInstance.project_id == pid, WorkflowAction.protected == True).limit(1))
    if unknown:
        protections.append("PROJECT_HAS_UNKNOWN_ACTIONS")
    row = await tombstone(session, pid, kind, key)
    return {"kind": kind, "object_key": str(key), "title": title, "references": refs,
            "protections": protections, "soft_delete_allowed": "ACTIVE_RUN" not in protections,
            "purge_enabled": False, "purge_blockers": ["F01_NOT_DELIVERED", *protections],
            "retention_revision": row.revision if row else 0, "state": row.state if row else "active"}


async def remove(session, pid, body, actor):
    await lock_scope(session, pid)
    info = await preview(session, pid, body.kind, body.object_key)
    require(info["soft_delete_allowed"], "ACTIVE_RUN_CANNOT_BE_DELETED")
    row = await tombstone(session, pid, body.kind, body.object_key)
    if row is not None and row.state == "deleted":
        return row
    require(body.expected_revision is None or body.expected_revision == (row.revision if row else 0), "RETENTION_REVISION_CONFLICT")
    now = datetime.now(UTC)
    audit = {"action": "soft_delete", "actor": actor, "reason": body.reason, "at": now.isoformat()}
    if row is None:
        row = RetentionRecord(id=identity(), project_id=pid, kind=body.kind, object_key=body.object_key,
            title=info["title"][:300], state="deleted", revision=1, deleted_at=now,
            retain_until=now + timedelta(days=get_settings().delivery_recycle_days), actor=actor,
            reason=body.reason, history=[audit])
        session.add(row)
    else:
        row.state, row.deleted_at, row.retain_until = "deleted", now, now + timedelta(days=get_settings().delivery_recycle_days)
        row.revision += 1
        row.actor, row.reason, row.history = actor, body.reason, [*row.history, audit]
    await session.flush()
    return row


async def restore(session, pid, record_id, body, actor):
    await lock_scope(session, pid)
    row = await session.get(RetentionRecord, record_id)
    require(row is not None and row.project_id == pid, "RETENTION_RECORD_NOT_FOUND", 404)
    require(row.revision == body.expected_revision and row.state == "deleted", "RETENTION_REVISION_CONFLICT")
    await target(session, pid, row.kind, row.object_key)
    row.state, row.revision = "active", row.revision + 1
    row.history = [*row.history, {"action": "restore", "actor": actor, "at": datetime.now(UTC).isoformat()}]
    return row


def forbid_purge():
    require(False, "PERMANENT_DELETION_DISABLED_UNTIL_F01", 423)


async def records(session, pid):
    result = []
    for row in await session.scalars(select(RetentionRecord).where(RetentionRecord.project_id == pid,
            RetentionRecord.state == "deleted").order_by(RetentionRecord.deleted_at.desc())):
        info = await preview(session, pid, row.kind, row.object_key)
        result.append({**info, "id": row.id, "revision": row.revision, "actor": row.actor, "reason": row.reason,
            "deleted_at": utc(row.deleted_at).isoformat(), "retain_until": utc(row.retain_until).isoformat(),
            "cleanup_due": utc(row.retain_until) <= datetime.now(UTC), "history": row.history})
    return result
