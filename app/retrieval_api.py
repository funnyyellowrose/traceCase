"""Human scoped retrieval and version indexing; no public worker ownership tokens."""
from fastapi import APIRouter, Depends, Query, Request
from pydantic import Field

from app import auth, materials, retrieval, retrieval_index as indexes, retrieval_sources as sources
from app.db import db_session
from app.delivery_api import access
from app.workflow_context import Search

router = APIRouter(prefix="/api/projects/{pid}/delivery", dependencies=[Depends(auth.require_user)])


class SearchInput(Search):
    version_ids: list[str] = Field(min_length=1, max_length=32)
    allow_historical: bool = False


class DecisionInput(materials.a.Input):
    expected_revision: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=1000)


@router.get("/retrieval/versions/{vid}")
async def index_status(pid: int, vid: str, request: Request):
    rank, _ = await access(request, pid)
    async with db_session(fenced=False) as session:
        return {**await indexes.status(session, pid, vid), "can_edit": rank in {"owner", "editor"}}


@router.post("/retrieval/versions/{vid}/build")
async def build_index(pid: int, vid: str, body: indexes.BuildInput, request: Request):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        job = await indexes.create(session, pid, vid, body, actor)
        return {"id": job.id, "state": job.state, "revision": job.revision, "result": job.result}


@router.post("/retrieval/jobs/{jid}/retry")
async def retry_index(pid: int, jid: str, body: materials.RetryInput, request: Request):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        job = await indexes.retry(session, pid, jid, body, actor)
        return {"id": job.id, "state": job.state, "revision": job.revision, "result": job.result}


@router.post("/retrieval/jobs/{jid}/cancel")
async def cancel_index(pid: int, jid: str, body: DecisionInput, request: Request):
    from app import delivery_services as services
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        job = await session.get(indexes.Job, jid)
        materials.a.require(job is not None and job.handler == indexes.HANDLER, "SERVICE_NOT_IN_PROJECT", 404)
        job = await materials.cancel(session, pid, jid, body.expected_revision, actor)
        services.audit(job, "index_cancel_reason", actor=actor, reason=body.reason)
        return {"id": job.id, "state": job.state, "revision": job.revision}


@router.post("/retrieval/jobs/{jid}/abandon")
async def abandon_index(pid: int, jid: str, body: DecisionInput, request: Request):
    from app import delivery_services as services, workflow_queue as queue
    from sqlalchemy import select
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        await queue.gate(session)
        job = await session.get(indexes.Job, jid)
        materials.a.require(job is not None and job.project_id == pid and job.handler == indexes.HANDLER, "SERVICE_NOT_IN_PROJECT", 404)
        materials.a.require(job.revision == body.expected_revision and job.state in {"needs_verification", "failed", "blocked", "cancelled"}, "SERVICE_REVISION_OR_STATE_CONFLICT")
        job.state, job.reason, job.revision = "cancelled", "EXPLICIT_PURE_INDEX_ABANDON", job.revision + 1
        for ticket in await session.scalars(select(indexes.WorkflowDispatch).where(indexes.WorkflowDispatch.service_id == jid, indexes.WorkflowDispatch.state.in_(queue.ACTIVE))):
            ticket.state = "superseded"
        services.audit(job, "abandoned", actor=actor, reason=body.reason)
        return {"id": job.id, "state": job.state, "revision": job.revision}


@router.post("/retrieval/search")
async def search_versions(pid: int, body: SearchInput, request: Request):
    await access(request, pid)
    return await retrieval.search(pid, body.version_ids, Search.model_validate(body.model_dump(exclude={"version_ids", "allow_historical"})), historical=body.allow_historical)


@router.get("/retrieval/versions/{vid}/chunks")
async def read_chunks(pid: int, vid: str, request: Request, offset: int = Query(default=0, ge=0),
        limit: int = Query(default=20, ge=1, le=50), allow_historical: bool = False):
    await access(request, pid)
    async with db_session(fenced=False) as session:
        return await sources.read_chunks(session, pid, vid, offset, limit, historical=allow_historical)


@router.get("/retrieval/queries/{qid}")
async def read_query(pid: int, qid: str, request: Request):
    from app.models import RetrievalQuery
    await access(request, pid)
    async with db_session(fenced=False) as session:
        row = await session.get(RetrievalQuery, qid)
        materials.a.require(row is not None and row.project_id == pid, "RETRIEVAL_QUERY_NOT_IN_PROJECT", 404)
        materials.a.require(row.sha256 == materials.a.digest(row.payload), "RETRIEVAL_QUERY_CHANGED")
        return {"id": row.id, "sha256": row.sha256, "payload": row.payload}
