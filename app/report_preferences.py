"""A stage binds one user's presentation default at submission time."""

from typing import Literal

from pydantic import Field
from sqlalchemy import select

from app.config import get_settings
from app.models import Environment, ProjectMember, ReportPreference, User, WorkflowEvent
from app.product_assets import Input, require

Language = Literal["zh-CN", "en"]


class PreferenceUpdate(Input):
    language: Language | None
    expected_revision: int = Field(ge=0)


async def preference(session, uid, pid, eid):
    environment = await session.get(Environment, eid)
    require(environment and environment.project_id == pid, "ENVIRONMENT_OUTSIDE_PROJECT", 404)
    return await session.get(ReportPreference, (uid, pid, eid))


async def save(session, uid, pid, eid, body):
    from app.workflows import lock_project

    await lock_project(session, pid)
    row = await preference(session, uid, pid, eid)
    require((row.revision if row else 0) == body.expected_revision, "PREFERENCE_REVISION_CHANGED")
    if row is None:
        row = ReportPreference(user_id=uid, project_id=pid, environment_id=eid)
        session.add(row)
    row.language, row.revision = body.language, body.expected_revision + 1
    await session.flush()
    return row


async def eligible_user(session, actor, pid):
    if (
        not actor.startswith("user:")
        or not actor[5:].isdecimal()
        or not get_settings().enable_memory
    ):
        return None
    user = await session.get(User, int(actor[5:]))
    if not user or not user.is_active:
        return None
    if user.is_admin or get_settings().shared_workspace or not get_settings().auth_enabled:
        return user.id
    member = await session.scalar(
        select(ProjectMember.id).where(
            ProjectMember.project_id == pid,
            ProjectMember.user_id == user.id,
            ProjectMember.role.in_(("owner", "editor")),
        )
    )
    return user.id if member else None


async def bind(session, actor, pid, body):
    if "report_language" in body.model_fields_set:
        return {"source": "current", "language": body.report_language}
    if body.environment_id is None:
        return None
    uid = await eligible_user(session, actor, pid)
    if uid is None:
        return None
    row = await preference(session, uid, pid, body.environment_id)
    if row and row.language:
        return {"source": "default", "owner": actor, "revision": row.revision}
    return None


async def resolve(session, envelope):
    event = await session.scalar(
        select(WorkflowEvent).where(
            WorkflowEvent.stage_id == envelope.stage_id, WorkflowEvent.event == "stage_created"
        )
    )
    binding = event.data.get("report_preference") if event else None
    if not binding:
        return None
    if binding["source"] == "current":
        return binding if binding["language"] else None
    uid = await eligible_user(session, binding["owner"], envelope.project_id)
    if uid is None:
        return None
    row = await preference(session, uid, envelope.project_id, envelope.environment_id)
    if row and row.revision == binding["revision"] and row.language:
        return {"source": "default", "language": row.language}
    return None
