"""Authenticated, project-scoped document lifecycle and retrieval endpoints."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import delete, func, select, update

from app import auth
from app.config import get_settings
from app.db import db_session
from app.knowledge import MAX_BYTES, MAX_DOCUMENTS, KnowledgeError, QueryInput, query, sha
from app.models import KnowledgeChunk as Chunk, KnowledgeDocument as Document, Project
from app.lifecycle import active_document_condition

router = APIRouter(
    prefix="/api/projects/{pid}/knowledge", dependencies=[Depends(auth.require_user)]
)
_queries = asyncio.Semaphore(4)


async def access(request, pid, role="viewer"):
    from app.api import _project_access

    if not get_settings().enable_knowledge:
        raise HTTPException(404, "KNOWLEDGE_DISABLED")
    result = await _project_access(request, pid, role)
    async with db_session(fenced=False) as s:
        if await s.get(Project, pid) is None:
            raise HTTPException(404, "PROJECT_NOT_FOUND")
    return result


async def payload(request, filename):
    if (
        len(filename) > 200
        or Path(filename).name != filename
        or Path(filename).suffix.lower() not in {".md", ".txt", ".pdf"}
    ):
        raise HTTPException(415, "DOCUMENT_FORMAT_UNSUPPORTED")
    content = bytearray()
    async for block in request.stream():
        content.extend(block)
        if len(content) > MAX_BYTES:
            raise HTTPException(413, "DOCUMENT_TOO_LARGE")
    if not content:
        raise HTTPException(400, "DOCUMENT_EMPTY")
    return bytes(content)


@router.get("/documents")
async def documents(pid: int, request: Request):
    role = await access(request, pid)
    async with db_session(fenced=False) as s:
        rows = (
            await s.scalars(
                select(Document)
                .where(Document.project_id == pid, active_document_condition(Document))
                .order_by(Document.created_at.desc())
            )
        ).all()
        return {
            "can_edit": role in {"owner", "editor"},
            "documents": [
                {
                    "id": d.id,
                    "title": d.title,
                    "filename": d.filename,
                    "version": d.version,
                    "status": d.status,
                    "error_code": d.error_code,
                    "sha256": d.sha256,
                    "index_signature": d.index_signature,
                }
                for d in rows
            ],
        }


@router.post("/documents")
async def upload(pid: int, request: Request, filename: str):
    await access(request, pid, "editor")
    source = await payload(request, filename)
    identity = uuid.uuid4().hex
    async with db_session(fenced=False) as s:
        await s.execute(update(Project).where(Project.id == pid).values(id=Project.id))
        count = await s.scalar(
            select(func.count()).select_from(Document).where(Document.project_id == pid)
        )
        if count >= MAX_DOCUMENTS:
            raise HTTPException(409, "PROJECT_DOCUMENT_LIMIT")
        s.add(
            Document(
                id=identity,
                project_id=pid,
                title=filename,
                filename=filename,
                source=source,
                sha256=sha(source),
            )
        )
    return {"id": identity, "status": "queued", "version": 1}


@router.put("/documents/{identity}")
async def replace(pid: int, identity: str, request: Request, filename: str, expected_version: int):
    await access(request, pid, "editor")
    source = await payload(request, filename)
    async with db_session(fenced=False) as s:
        changed = await s.execute(
            update(Document)
            .where(
                Document.id == identity,
                Document.project_id == pid,
                Document.version == expected_version,
                active_document_condition(Document),
            )
            .values(
                filename=filename,
                title=filename,
                source=source,
                sha256=sha(source),
                version=expected_version + 1,
                status="queued",
                owner=None,
                lease_expires_at=None,
                index_signature=None,
                error_code=None,
                updated_at=datetime.now(UTC),
            )
        )
        if not changed.rowcount:
            raise HTTPException(409, "DOCUMENT_VERSION_CONFLICT")
        await s.execute(delete(Chunk).where(Chunk.document_id == identity, Chunk.project_id == pid))
    return {"id": identity, "version": expected_version + 1, "status": "queued"}


@router.post("/documents/{identity}/retry")
async def retry(pid: int, identity: str, request: Request, expected_version: int):
    await access(request, pid, "editor")
    async with db_session(fenced=False) as s:
        changed = await s.execute(
            update(Document)
            .where(
                Document.id == identity,
                Document.project_id == pid,
                Document.version == expected_version,
                Document.status.in_(["failed", "ready"]),
                active_document_condition(Document),
            )
            .values(
                status="queued",
                version=expected_version + 1,
                owner=None,
                lease_expires_at=None,
                index_signature=None,
                error_code=None,
            )
        )
        if not changed.rowcount:
            raise HTTPException(409, "DOCUMENT_VERSION_CONFLICT")
        await s.execute(delete(Chunk).where(Chunk.document_id == identity, Chunk.project_id == pid))
    return {"status": "queued"}


@router.delete("/documents/{identity}")
async def remove(pid: int, identity: str, request: Request):
    if get_settings().enable_delivery_workflow:
        from app.api import _project_access
        from app.lifecycle import remove as soft_remove, DeleteInput
        await _project_access(request, pid, "editor")
        user = await auth.current_user(request)
        async with db_session(fenced=False) as s:
            row = await soft_remove(s, pid, DeleteInput(kind="document", object_key=identity, reason="旧资料删除入口"),
                                    f"user:{user.id}" if user else "local:human")
            return {"deleted": identity, "soft_deleted": True, "retention_id": row.id}
    await access(request, pid, "editor")
    async with db_session(fenced=False) as s:
        await s.execute(delete(Chunk).where(Chunk.document_id == identity, Chunk.project_id == pid))
        changed = await s.execute(
            delete(Document).where(Document.id == identity, Document.project_id == pid)
        )
        if not changed.rowcount:
            raise HTTPException(404, "DOCUMENT_NOT_FOUND")
    return {"deleted": identity}


@router.get("/sources/{identity}")
async def source(pid: int, identity: str, request: Request):
    await access(request, pid)
    async with db_session(fenced=False) as s:
        row = (
            await s.execute(
                select(Chunk, Document)
                .join(Document, Document.id == Chunk.document_id)
                .where(
                    Chunk.id == identity,
                    Chunk.project_id == pid,
                    Document.project_id == pid,
                    Document.status == "ready",
                    active_document_condition(Document),
                    Chunk.version == Document.version,
                )
            )
        ).first()
        if row is None:
            raise HTTPException(404, "SOURCE_EXPIRED")
        chunk, doc = row
        return {
            "text": chunk.text,
            "filename": doc.filename,
            "version": chunk.version,
            "page": chunk.page,
            "line_start": chunk.line_start,
            "line_end": chunk.line_end,
        }


@router.post("/query")
async def search(pid: int, request: Request, body: QueryInput):
    await access(request, pid)
    try:
        async with asyncio.timeout(50):
            async with _queries:
                return await query(pid, body)
    except TimeoutError:
        raise HTTPException(504, "KNOWLEDGE_QUERY_TIMEOUT") from None
    except KnowledgeError as exc:
        raise HTTPException(exc.status, exc.code) from None
