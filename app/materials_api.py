"""Authenticated project-scoped material intake, previews and explicit publication."""
from urllib.parse import quote

from fastapi import APIRouter, Depends, Header, Query, Request, Response

from app import auth, materials
from app.config import get_settings
from app.db import db_session
from app.delivery_api import access
from app.lifecycle import RestoreInput

router = APIRouter(prefix="/api/projects/{pid}/delivery", dependencies=[Depends(auth.require_user)])


@router.get("/materials")
async def list_materials(pid: int, request: Request):
    rank, _ = await access(request, pid)
    async with db_session(fenced=False) as session:
        return {"items": await materials.list_uploads(session, pid), "can_edit": rank in {"owner", "editor"},
                "queue_enabled": get_settings().enable_delivery_queue,
                "max_bytes": get_settings().delivery_material_max_bytes}


@router.post("/materials")
async def upload_material(pid: int, request: Request, filename: str = Query(min_length=1, max_length=200),
        target_asset_id: str | None = None, expected_revision: int = Query(default=0, ge=0),
        request_key: str = Header(alias="Idempotency-Key", min_length=8, max_length=100)):
    _, actor = await access(request, pid, "editor")
    materials.validate_filename(filename)
    materials.a.require(get_settings().enable_delivery_queue, "DELIVERY_QUEUE_DISABLED", 423)
    content = bytearray()
    async for block in request.stream():
        content.extend(block)
        materials.a.require(len(content) <= get_settings().delivery_material_max_bytes, "MATERIAL_SIZE_INVALID", 413)
    async with db_session(fenced=False) as session:
        source, replayed = await materials.upload(session, pid, filename, bytes(content), actor, request_key,
            target_asset_id=target_asset_id, expected_revision=expected_revision)
        return {**await materials.present(session, source), "replayed": replayed}


@router.get("/materials/{uid}")
async def material_detail(pid: int, uid: str, request: Request):
    await access(request, pid)
    async with db_session(fenced=False) as session:
        return await materials.present(session, await materials.get_upload(session, pid, uid))


@router.get("/materials/{uid}/original")
async def original_file(pid: int, uid: str, request: Request):
    await access(request, pid)
    async with db_session(fenced=False) as session:
        source = await materials.get_upload(session, pid, uid)
        return Response(source.source, media_type="application/octet-stream", headers={
            "Content-Disposition": "attachment; filename*=UTF-8''" + quote(source.filename, safe=""),
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@router.post("/materials/{uid}/retry")
async def retry_material(pid: int, uid: str, body: materials.RetryInput, request: Request):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        row = await materials.retry(session, pid, uid, body, actor)
        return {"id": row.id, "state": row.state, "revision": row.revision}


@router.post("/material-jobs/{jid}/cancel")
async def cancel_material(pid: int, jid: str, body: RestoreInput, request: Request):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        row = await materials.cancel(session, pid, jid, body.expected_revision, actor)
        return {"id": row.id, "state": row.state, "revision": row.revision}


@router.get("/material-parses/{parse_id}")
async def parse_preview(pid: int, parse_id: str, request: Request,
        offset: int = Query(default=0, ge=0), limit: int = Query(default=20, ge=1, le=50)):
    await access(request, pid)
    async with db_session(fenced=False) as session:
        return await materials.preview(session, pid, parse_id, offset, limit)


@router.post("/material-parses/{parse_id}/publish")
async def publish_material(pid: int, parse_id: str, body: materials.PublishInput, request: Request):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        return await materials.publish(session, pid, parse_id, body, actor)
