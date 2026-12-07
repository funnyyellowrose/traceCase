"""Authenticated human defect, retest and regression operations on the new workflow."""
from fastapi import APIRouter, Depends, Request
from pydantic import Field
from sqlalchemy import select

from app import auth, product_assets as a, defect_lifecycle as defects, regression
from app.db import db_session
from app.config import get_settings
from app.delivery_api import access
from app.models import Issue, IssueComment, User, ProjectMember

router = APIRouter(prefix="/api/projects/{pid}/delivery", dependencies=[Depends(auth.require_user)])


@router.get("/defects")
async def list_defects(pid: int, request: Request):
    await access(request, pid)
    async with db_session(fenced=False) as session:
        rows = await session.scalars(select(Issue).where(
            Issue.project_id == pid, Issue.defect_revision.is_not(None)).order_by(Issue.id.desc()))
        return {"items": [await defects.present(session, issue) for issue in rows]}


@router.post("/defects")
async def create_defect(pid: int, body: defects.CandidateInput, request: Request):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        i = await defects.candidate(session, pid, body, actor)
        return await defects.present(session, i)


@router.get("/defects/{iid}")
async def get_defect(pid: int, iid: int, request: Request):
    await access(request, pid)
    async with db_session(fenced=False) as session:
        return await defects.present(session, await defects.load(session, pid, iid))


@router.post("/defects/{iid}/decisions")
async def decide(pid: int, iid: int, body: defects.DecisionInput, request: Request):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        return await defects.present(session, await defects.decide(session, pid, iid, body, actor))


class MetadataInput(a.Input):
    expected_revision: int = Field(ge=1)
    title: str = Field(min_length=1, max_length=400)
    severity: str = Field(pattern=r"^(low|medium|high|critical)$")
    assignee_user_id: int | None = None
    request_key: str = Field(min_length=8, max_length=100)


@router.post("/defects/{iid}/metadata")
async def metadata(pid: int, iid: int, body: MetadataInput, request: Request):
    _, actor = await access(request, pid, "editor")
    a.require(get_settings().delivery_defect_mutations_enabled, "DEFECT_MUTATIONS_DISABLED", 423)
    async with db_session(fenced=False) as session:
        await a.lock_scope(session, pid)
        i = await defects.load(session, pid, iid)
        old, fingerprint = await defects.prior(session, pid, f"defect:{iid}", body, actor)
        if not old:
            a.require(i.defect_revision == body.expected_revision, "DEFECT_REVISION_CONFLICT")
            if body.assignee_user_id is not None:
                user = await session.get(User, body.assignee_user_id)
                member = await session.scalar(select(ProjectMember).where(ProjectMember.project_id == pid,
                    ProjectMember.user_id == body.assignee_user_id))
                a.require(user is not None and user.is_active and member is not None, "ASSIGNEE_NOT_IN_PROJECT", 422)
            i.title, i.severity, i.assignee_user_id = body.title, body.severity, body.assignee_user_id
            i.defect_revision += 1
            await defects.record(session, pid, f"defect:{iid}", body, actor, fingerprint, event="metadata", revision=i.defect_revision)
        return await defects.present(session, i)


class CommentInput(a.Input):
    body: str = Field(min_length=1, max_length=8000)
    request_key: str = Field(min_length=8, max_length=100)


@router.post("/defects/{iid}/comments")
async def comment(pid: int, iid: int, body: CommentInput, request: Request):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        await a.lock_scope(session, pid)
        await defects.load(session, pid, iid)
        old, fingerprint = await defects.prior(session, pid, f"defect:{iid}", body, actor)
        if old:
            return {"id": old.payload["comment_id"]}
        row = IssueComment(issue_id=iid, body=body.body, author=actor)
        session.add(row)
        await session.flush()
        await defects.record(session, pid, f"defect:{iid}", body, actor, fingerprint, event="comment", comment_id=row.id)
        return {"id": row.id}


@router.post("/defects/{iid}/retests")
async def create_retest(pid: int, iid: int, body: defects.RetestInput, request: Request):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        return await defects.retest_present(session, await defects.retest_create(session, pid, iid, body, actor))


@router.post("/retests/{rid}/start")
async def start_retest(pid: int, rid: str, body: defects.StartInput, request: Request):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        return await defects.retest_present(session, await defects.retest_start(session, pid, rid, body, actor))


@router.get("/retests/{rid}")
async def get_retest(pid: int, rid: str, request: Request):
    await access(request, pid)
    async with db_session(fenced=False) as session:
        return await defects.retest_present(session, await defects.retest_load(session, pid, rid))


@router.get("/regression-impacts")
async def impacts(pid: int, request: Request):
    await access(request, pid)
    async with db_session(fenced=False) as session:
        return {"items": await regression.impacts(session, pid)}


@router.post("/change-impacts/{iid}/decisions")
async def maintain(pid: int, iid: str, body: regression.MaintenanceInput, request: Request):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        return await regression.maintenance(session, pid, iid, body, actor)


@router.get("/regression-sets")
async def sets(pid: int, request: Request):
    await access(request, pid)
    async with db_session(fenced=False) as session:
        return {"items": await regression.sets(session, pid)}


@router.post("/regression-sets")
async def create_set(pid: int, body: regression.SetInput, request: Request):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        return await regression.set_create(session, pid, body, actor)
