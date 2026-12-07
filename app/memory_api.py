"""Project memory management and explicit run preview."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select, update

from app import auth, memory as m
from app.config import get_settings
from app.db import db_session
from app.models import Project, ProjectMemory, Run, RunResult, TestCase

router = APIRouter(prefix="/api/projects/{pid}/memory", dependencies=[Depends(auth.require_user)])


async def access(request, pid, role="viewer"):
    from app.api import _project_access

    if not get_settings().enable_memory:
        raise HTTPException(404, "MEMORY_DISABLED")
    return await _project_access(request, pid, role)


async def project_case(s, pid, cid):
    project, case = await s.get(Project, pid), await s.get(TestCase, cid)
    if not project or not case or case.project_id != pid:
        raise HTTPException(404, "MEMORY_CASE_NOT_FOUND")
    return project, case


@router.get("")
async def listing(pid: int, request: Request):
    role = await access(request, pid)
    async with db_session() as s:
        rows = await s.scalars(
            select(ProjectMemory).where(ProjectMemory.project_id == pid).order_by(ProjectMemory.id)
        )
        return dict(
            items=[m.present(row) for row in rows if row.status != "deleted"],
            can_edit=role in {"editor", "owner"},
            can_review=role == "owner",
        )


@router.post("")
async def create(pid: int, request: Request, body: m.RuleInput, result_id: int | None = None):
    await access(request, pid, "editor")
    rule = m.checked_rule(body)
    source = {"kind": "manual"}
    async with db_session() as s:
        project = await s.get(Project, pid)
        if not project:
            raise HTTPException(404, "PROJECT_NOT_FOUND")
        from app.models import Environment

        if body.environment_id is not None:
            env = await s.get(Environment, body.environment_id)
            if env is None or env.project_id != pid:
                raise HTTPException(404, "MEMORY_ENVIRONMENT_NOT_FOUND")
        if result_id is not None:
            result = await s.get(RunResult, result_id)
            run = await s.get(Run, result.run_id) if result else None
            if not run or run.project_id != pid:
                raise HTTPException(404, "MEMORY_RESULT_NOT_FOUND")
            _, case = await project_case(s, pid, result.case_id)
            page, _ = await m.context(s, project, case, run.environment_id)
            if (
                result.status != "passed"
                or run.status != "completed"
                or body.page != page
                or body.environment_id != run.environment_id
                or body.tag not in (case.tags or [])
            ):
                raise HTTPException(422, "MEMORY_REPORT_SCOPE_MISMATCH")
            steps = m.extract_steps(result.diagnostics or [])
            if not steps or body.kind != "separate_steps":
                raise HTTPException(422, "MEMORY_NO_SUPPORTED_REPORT_PATTERN")
            source = {
                "kind": "report_candidate",
                "result_id": result.id,
                "run_id": run.id,
                "steps": steps,
            }
        row = ProjectMemory(
            id=uuid4().hex,
            project_id=pid,
            rule=rule,
            source=source,
            expires_at=datetime.now(UTC) + timedelta(days=body.valid_days),
        )
        s.add(row)
        await s.flush()
        return m.present(row)


@router.post("/failure-candidates")
async def failure_candidate(pid: int, request: Request, body: m.FailureInput):
    await access(request, pid, "editor")
    rule = m.checked_rule(body)
    async with db_session() as session:
        source = await m.failure_source(session, pid, body.attempt_id, rule)
        row = ProjectMemory(id=uuid4().hex, project_id=pid, rule=rule, source=source,
                            expires_at=datetime.now(UTC) + timedelta(days=body.valid_days))
        session.add(row)
        await session.flush()
        return m.present(row)


@router.put("/{identity}")
async def edit(pid: int, identity: str, request: Request, revision: int, body: m.RuleInput):
    await access(request, pid, "editor")
    rule = m.checked_rule(body)
    async with db_session() as s:
        original = await s.get(ProjectMemory, identity)
        if not original or original.project_id != pid or original.status == "deleted":
            raise HTTPException(404, "MEMORY_NOT_FOUND")
        source = ({"kind": "manual"} if original.source.get("kind") != "failure_candidate" else
                  await m.failure_source(s, pid, original.source["attempt_id"], rule))
        from app.models import Environment

        if body.environment_id is not None:
            env = await s.get(Environment, body.environment_id)
            if env is None or env.project_id != pid:
                raise HTTPException(404, "MEMORY_ENVIRONMENT_NOT_FOUND")
        changed = await s.execute(
            update(ProjectMemory).execution_options(synchronize_session=False)
            .where(
                ProjectMemory.project_id == pid,
                ProjectMemory.id == identity,
                ProjectMemory.revision == revision,
                ProjectMemory.status != "deleted",
            )
            .values(
                rule=rule,
                source=source,
                status="draft",
                revision=revision + 1,
                review=None,
                review_history=[*(original.review_history or ([original.review] if original.review else [])),
                                {"action": "edit", "revision": revision + 1, "verified_at": datetime.now(UTC).isoformat()}],
                expires_at=datetime.now(UTC) + timedelta(days=body.valid_days),
            )
        )
        if not changed.rowcount:
            raise HTTPException(409, "MEMORY_REVISION_CHANGED")
    return {"status": "draft"}


@router.post("/{identity}/review")
async def review(pid: int, identity: str, request: Request, revision: int, approve: bool):
    await access(request, pid, "owner")
    user = await auth.current_user(request)
    now = datetime.now(UTC)
    conditions = [
        ProjectMemory.project_id == pid,
        ProjectMemory.id == identity,
        ProjectMemory.revision == revision,
    ]
    if approve:
        conditions.extend([ProjectMemory.status == "draft", ProjectMemory.expires_at > now])
    else:
        conditions.append(ProjectMemory.status == "approved")
    async with db_session() as s:
        original = await s.get(ProjectMemory, identity)
        if not original or original.project_id != pid:
            raise HTTPException(404, "MEMORY_NOT_FOUND")
        event = {"user_id": user.id if user else None, "actor": "account" if user else "local",
                 "action": "approve" if approve else "revoke", "verified_at": now.isoformat(), "revision": revision + 1}
        changed = await s.execute(
            update(ProjectMemory).execution_options(synchronize_session=False)
            .where(*conditions)
            .values(
                status="approved" if approve else "revoked",
                revision=revision + 1,
                review=event,
                review_history=[*(original.review_history or ([original.review] if original.review else [])), event],
            )
        )
        if not changed.rowcount:
            raise HTTPException(409, "MEMORY_REVISION_OR_STATE_CHANGED")
    return {"ok": True}


@router.delete("/{identity}")
async def remove(pid: int, identity: str, request: Request, revision: int):
    await access(request, pid, "owner")
    async with db_session() as s:
        original = await s.get(ProjectMemory, identity)
        if not original or original.project_id != pid or original.status == "deleted":
            raise HTTPException(404, "MEMORY_NOT_FOUND")
        changed = await s.execute(
            update(ProjectMemory).execution_options(synchronize_session=False).where(
                ProjectMemory.project_id == pid,
                ProjectMemory.id == identity,
                ProjectMemory.revision == revision,
            ).values(status="deleted", revision=revision + 1,
                     review_history=[*(original.review_history or ([original.review] if original.review else [])),
                                     {"action": "delete", "revision": revision + 1, "verified_at": datetime.now(UTC).isoformat()}])
        )
        if not changed.rowcount:
            raise HTTPException(409, "MEMORY_REVISION_CHANGED")
    return {"ok": True}


@router.post("/preview")
async def preview(pid: int, request: Request, body: m.Scope):
    from app.api import _default_env_id

    await access(request, pid, "editor")
    async with db_session() as s:
        project, case = await project_case(s, pid, body.case_id)
        return await m.preview(s, project, case, await _default_env_id(s, pid), body.release)
