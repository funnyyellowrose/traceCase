"""C01 upload -> bounded parse -> human preview -> immutable source publication."""
from datetime import UTC, datetime
import hashlib
from pathlib import PurePath

from pydantic import Field
from sqlalchemy import select

from app import delivery_services as services, product_assets as a, workflow_queue as queue
from app.config import get_settings
from app.models import MaterialUpload as Upload, MaterialParse as Parse
from app.models import DeliveryServiceJob as Job, ProductAsset, ProductVersion, WorkflowDispatch
from app.lifecycle import active, visible


class PublishInput(a.Input):
    expected_revision: int = Field(ge=0)
    parse_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    acknowledged_warnings: list[str] = Field(default_factory=list, max_length=512)
    reason: str = Field(min_length=1, max_length=1000)


class RetryInput(a.Input):
    expected_job_id: str
    expected_revision: int = Field(ge=1)
    request_key: str = Field(min_length=8, max_length=100)
    reason: str = Field(min_length=1, max_length=1000)


def validate_filename(filename):
    a.require(isinstance(filename, str) and 1 <= len(filename) <= 200 and PurePath(filename).name == filename
              and "\\" not in filename and not any(ord(c) < 32 for c in filename), "MATERIAL_FILENAME_INVALID", 422)
    a.require(PurePath(filename).suffix.lower() in {".docx", ".pdf", ".md", ".xlsx"}, "MATERIAL_FORMAT_UNSUPPORTED", 415)


async def upload(session, pid, filename, data, actor, request_key, *, target_asset_id=None, expected_revision=0):
    validate_filename(filename)
    a.require(8 <= len(request_key) <= 100, "IDEMPOTENCY_KEY_REQUIRED", 422)
    a.require(0 < len(data) <= get_settings().delivery_material_max_bytes, "MATERIAL_SIZE_INVALID", 413)
    await queue.gate(session)
    await a.lock_scope(session, pid)
    source_hash = hashlib.sha256(data).hexdigest()
    fingerprint = a.digest({"pid": pid, "filename": filename, "source_sha256": source_hash, "actor": actor,
                            "target_asset_id": target_asset_id, "expected_revision": expected_revision})
    previous = await session.scalar(select(Upload).where(Upload.request_key == request_key))
    if previous:
        a.require(previous.request_sha256 == fingerprint, "IDEMPOTENCY_KEY_REUSED")
        return previous, True
    if target_asset_id:
        asset = await session.get(ProductAsset, target_asset_id)
        a.require(asset is not None and asset.project_id == pid and asset.kind == "source", "SOURCE_ASSET_NOT_IN_PROJECT", 404)
        await active(session, pid, "asset", asset.id)
        a.require(asset.revision == expected_revision, "ASSET_REVISION_CONFLICT")
    else:
        a.require(expected_revision == 0, "NEW_MATERIAL_REQUIRES_REVISION_ZERO", 422)
    row = Upload(id=a.identity(), project_id=pid, filename=filename, title=filename, source=data,
        source_sha256=source_hash, target_asset_id=target_asset_id, expected_revision=expected_revision,
        created_by=actor, request_key=request_key, request_sha256=fingerprint)
    session.add(row)
    await session.flush()
    await services.create(session, row, a.digest({"upload_request": request_key}), actor)
    return row, False


async def get_upload(session, pid, uid):
    row = await session.get(Upload, uid)
    a.require(row is not None and row.project_id == pid, "MATERIAL_NOT_IN_PROJECT", 404)
    return row


async def get_parse(session, pid, parse_id):
    row = await session.get(Parse, parse_id)
    a.require(row is not None, "MATERIAL_PARSE_NOT_FOUND", 404)
    source = await get_upload(session, pid, row.upload_id)
    a.require(row.sha256 == a.digest(row.payload) and row.source_sha256 == source.source_sha256,
              "MATERIAL_PARSE_HASH_CHANGED")
    return row, source


async def target(session, upload):
    if upload.target_asset_id:
        return await session.get(ProductAsset, upload.target_asset_id)
    published = await session.scalar(select(ProductAsset).join(ProductVersion).join(Parse, Parse.publication_version_id == ProductVersion.id)
        .where(Parse.upload_id == upload.id).order_by(Parse.publication_created_at).limit(1))
    return published


async def present(session, upload):
    jobs = list(await session.scalars(select(Job).where(Job.upload_id == upload.id).order_by(Job.created_at.desc(), Job.id.desc())))
    parsed = list(await session.scalars(select(Parse).where(Parse.upload_id == upload.id).order_by(Parse.created_at.desc(), Parse.id.desc())))
    publications = (await session.execute(select(Parse, ProductVersion)
        .join(ProductVersion, ProductVersion.id == Parse.publication_version_id).where(Parse.upload_id == upload.id))).all()
    asset = await target(session, upload)
    return {"id": upload.id, "filename": upload.filename, "title": upload.title, "bytes": len(upload.source),
        "source_sha256": upload.source_sha256, "created_by": upload.created_by,
        "created_at": upload.created_at.replace(tzinfo=UTC).isoformat(),
        "target_asset_id": asset.id if asset else None, "target_revision": asset.revision if asset else 0,
        "expected_upload_revision": upload.expected_revision,
        "jobs": [{"id": j.id, "state": j.state, "revision": j.revision, "attempt": j.attempt, "reason": j.reason,
                  "result": j.result, "history": j.history} for j in jobs],
        "parses": [{"id": p.id, "sha256": p.sha256, "parser_version": p.parser_version, "complete": p.payload["complete"],
                    "chunks": len(p.payload["chunks"]), "warnings": len(p.payload["warnings"])} for p in parsed],
        "publications": [{"id": p.publication_id, "parse_id": p.id, "version_id": v.id, "number": v.number,
                          "asset_id": v.asset_id, "actor": p.publication_actor} for p, v in publications]}


async def list_uploads(session, pid):
    rows = list(await session.scalars(select(Upload).where(Upload.project_id == pid).order_by(Upload.created_at.desc(), Upload.id.desc())))
    return [await present(session, row) for row in await visible(session, pid, "upload", rows)]


async def preview(session, pid, parse_id, offset=0, limit=20):
    parsed, source = await get_parse(session, pid, parse_id)
    asset = await target(session, source)
    return {"id": parsed.id, "upload_id": source.id, "filename": source.filename, "sha256": parsed.sha256,
        "source_sha256": source.source_sha256, "parser_version": parsed.parser_version,
        "parser_sha256": parsed.parser_sha256, "complete": parsed.payload["complete"],
        "warnings": [{**w, "id": a.digest(w)} for w in parsed.payload["warnings"]],
        "total_chars": len(parsed.payload["text"]), "total_chunks": len(parsed.payload["chunks"]),
        "chunks": parsed.payload["chunks"][offset:offset + limit], "offset": offset,
        "next_offset": offset + limit if offset + limit < len(parsed.payload["chunks"]) else None,
        "target_asset_id": asset.id if asset else None, "target_revision": asset.revision if asset else 0}


async def publish(session, pid, parse_id, body, actor):
    await a.lock_scope(session, pid)
    parsed, source = await get_parse(session, pid, parse_id)
    await active(session, pid, "upload", source.id)
    a.require(body.parse_sha256 == parsed.sha256, "MATERIAL_PARSE_HASH_CHANGED")
    if parsed.publication_id is not None:
        value, asset = await a.version(session, pid, parsed.publication_version_id)
        a.require(parsed.publication_actor == actor and parsed.publication_warnings ==
                  [{"warning_ids": sorted(body.acknowledged_warnings), "reason": body.reason,
                    "expected_revision": body.expected_revision}], "MATERIAL_ALREADY_PUBLISHED_WITH_DIFFERENT_DECISION")
        return await a.present(session, value, asset)
    a.require(parsed.payload["complete"], "MATERIAL_INCOMPLETE_CANNOT_PUBLISH")
    warnings = sorted({a.digest(w) for w in parsed.payload["warnings"]})
    a.require(sorted(body.acknowledged_warnings) == warnings, "MATERIAL_WARNINGS_MUST_BE_ACKNOWLEDGED")
    content = {"text": parsed.payload["text"], "filename": source.filename, "parse_id": parsed.id,
        "parse_sha256": parsed.sha256, "parser_version": parsed.parser_version,
        "source_sha256": source.source_sha256, "parse_warnings": parsed.payload["warnings"],
        "warning_count": len(warnings)}
    asset = await target(session, source)
    if asset is None:
        a.require(body.expected_revision == 0, "ASSET_REVISION_CONFLICT")
        asset, value = await a.create(session, pid, a.AssetInput(kind="source", title=source.title, content=content),
            actor, source=source.source, origin="material_upload")
    else:
        a.require(asset.project_id == pid and asset.kind == "source", "SOURCE_ASSET_NOT_IN_PROJECT", 404)
        # Replacing an already approved source always creates a new unreviewed version.
        value = await a.append_version(session, asset, source.title, content, [], actor,
            expected=body.expected_revision, source=source.source, origin="material_upload")
    parsed.publication_id = a.identity()
    parsed.publication_version_id = value.id
    parsed.publication_actor = actor
    parsed.publication_warnings = [{"warning_ids": sorted(body.acknowledged_warnings), "reason": body.reason,
                                    "expected_revision": body.expected_revision}]
    parsed.publication_created_at = datetime.now(UTC)
    await session.flush()
    return await a.present(session, value, asset)


async def retry(session, pid, uid, body, actor):
    await queue.gate(session)
    await a.lock_scope(session, pid)
    source = await get_upload(session, pid, uid)
    await active(session, pid, "upload", uid)
    previous = await session.scalar(select(Job).where(Job.request_key == body.request_key))
    if previous:
        return await services.create(session, source, body.request_key, actor, request_data=body.model_dump())
    old = await session.get(Job, body.expected_job_id)
    a.require(old is not None and old.upload_id == uid and old.project_id == pid, "SERVICE_NOT_IN_PROJECT", 404)
    a.require(old.revision == body.expected_revision and old.state in {"completed", "failed", "cancelled", "blocked", "needs_verification"},
              "SERVICE_REVISION_OR_STATE_CONFLICT")
    current = await session.scalar(select(Job).where(Job.upload_id == uid).order_by(Job.created_at.desc(), Job.id.desc()).limit(1))
    a.require(current.id == old.id, "SERVICE_REVISION_OR_STATE_CONFLICT")
    if old.state == "needs_verification":
        old.state, old.reason, old.revision = "cancelled", "EXPLICIT_PURE_PARSE_RETRY", old.revision + 1
        services.audit(old, "explicit_retry", actor=actor, reason=body.reason)
        for ticket in await session.scalars(select(WorkflowDispatch).where(WorkflowDispatch.service_id == old.id,
                WorkflowDispatch.state.in_(queue.ACTIVE))):
            ticket.state = "superseded"
    return await services.create(session, source, body.request_key, actor, request_data=body.model_dump())


async def cancel(session, pid, jid, expected_revision, actor):
    await queue.gate(session)
    job = await session.get(Job, jid)
    a.require(job is not None and job.project_id == pid, "SERVICE_NOT_IN_PROJECT", 404)
    a.require(job.revision == expected_revision and job.state in {"queued", "running"}, "SERVICE_REVISION_OR_STATE_CONFLICT")
    tickets = list(await session.scalars(select(WorkflowDispatch).where(WorkflowDispatch.service_id == jid,
        WorkflowDispatch.state.in_(queue.ACTIVE))))
    for ticket in tickets:
        ticket.state = "cancelled" if job.state == "queued" else "cancelling"
    if job.state == "queued":
        job.state, job.revision, job.reason = "cancelled", job.revision + 1, "USER_CANCELLED"
    services.audit(job, "cancel_requested", actor=actor)
    return job
