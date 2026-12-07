"""Local B01-B03 project-scoped human operations; no worker tokens over HTTP."""
from fastapi import APIRouter, Depends, Request
from sqlalchemy import select

from app import auth, product_assets as assets, report_preferences, workflows
from app.config import get_settings
from app.db import db_session
from app.models import ProductAsset, ProductVersion, Project, WorkflowInstance
from app.lifecycle import DeleteInput, RestoreInput
from app.workflow_queue import CapacityInput, FixtureInput

router = APIRouter(prefix="/api/projects/{pid}/delivery", dependencies=[Depends(auth.require_user)])


async def access(request, pid, role="viewer"):
    from app.api import _project_access

    assets.require(get_settings().enable_delivery_workflow, "DELIVERY_WORKFLOW_DISABLED", 404)
    rank = await _project_access(request, pid, role)
    async with db_session(fenced=False) as session:
        assets.require(await session.get(Project, pid) is not None, "PROJECT_NOT_FOUND", 404)
    user = await auth.current_user(request)
    if user and get_settings().enable_delivery_queue:
        from app.workflow_queue import collaboration
        async with db_session(fenced=False) as session:
            await collaboration(session, user.id)
    return rank, f"user:{user.id}" if user else "local:human"


@router.get("/me/environments/{eid}/report-language")
async def get_report_language(pid: int, eid: int, request: Request):
    await access(request, pid)
    user = await auth.current_user(request)
    assets.require(user is not None, "ACCOUNT_REQUIRED", 401)
    assets.require(get_settings().enable_memory, "MEMORY_DISABLED", 404)
    async with db_session(fenced=False) as session:
        row = await report_preferences.preference(session, user.id, pid, eid)
        return {"language": row.language if row else None, "revision": row.revision if row else 0}


@router.put("/me/environments/{eid}/report-language")
async def set_report_language(pid: int, eid: int, request: Request, body: report_preferences.PreferenceUpdate):
    await access(request, pid)
    user = await auth.current_user(request)
    assets.require(user is not None, "ACCOUNT_REQUIRED", 401)
    assets.require(get_settings().enable_memory, "MEMORY_DISABLED", 404)
    async with db_session(fenced=False) as session:
        row = await report_preferences.save(session, user.id, pid, eid, body)
        return {"language": row.language, "revision": row.revision}


@router.get("/assets")
async def list_assets(pid: int, request: Request):
    rank, _ = await access(request, pid)
    async with db_session(fenced=False) as session:
        rows = (await session.execute(select(ProductVersion, ProductAsset).join(ProductAsset,
            ProductAsset.id == ProductVersion.asset_id).where(ProductAsset.project_id == pid,
            ProductVersion.number == ProductAsset.revision).order_by(ProductAsset.created_at, ProductAsset.id))).all()
        from app.lifecycle import is_deleted
        return {"can_edit": rank in {"owner", "editor"},
                "items": [await assets.present(session, value, asset) for value, asset in rows
                          if not await is_deleted(session, pid, "asset", asset.id)]}


@router.post("/assets")
async def create_asset(pid: int, request: Request, body: assets.AssetInput):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        asset, value = await assets.create(session, pid, body, actor)
        return await assets.present(session, value, asset)


@router.post("/assets/{aid}/versions")
async def revise_asset(pid: int, aid: str, request: Request, body: assets.RevisionInput):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        asset = await session.scalar(select(ProductAsset).where(ProductAsset.id == aid, ProductAsset.project_id == pid))
        assets.require(asset is not None, "ASSET_NOT_FOUND_IN_PROJECT", 404)
        value = await assets.append_version(session, asset, body.title, body.content, body.dependencies,
                                            actor, expected=body.expected_revision)
        return await assets.present(session, value, asset)


@router.get("/assets/{aid}/versions")
async def version_history(pid: int, aid: str, request: Request):
    await access(request, pid)
    async with db_session(fenced=False) as session:
        asset = await session.scalar(select(ProductAsset).where(ProductAsset.id == aid, ProductAsset.project_id == pid))
        assets.require(asset is not None, "ASSET_NOT_FOUND_IN_PROJECT", 404)
        values = list(await session.scalars(select(ProductVersion).where(ProductVersion.asset_id == aid)
                                            .order_by(ProductVersion.number.desc())))
        return {"items": [await assets.present(session, value, asset) for value in values]}


@router.get("/versions/{vid}")
async def read_version(pid: int, vid: str, request: Request):
    await access(request, pid)
    async with db_session(fenced=False) as session:
        value, asset = await assets.version(session, pid, vid)
        return await assets.present(session, value, asset)


@router.post("/versions/{vid}/reviews")
async def review_version(pid: int, vid: str, body: assets.ReviewInput, request: Request):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        review, replayed = await assets.review(session, pid, vid, body, actor)
        return {"id": review.id, "decision": review.decision, "replayed": replayed}


@router.post("/legacy-import")
async def import_legacy(pid: int, request: Request):
    await access(request, pid, "owner")
    async with db_session(fenced=False) as session:
        imported = await assets.backfill(session, pid)
        return {"imported": imported, "approved": 0}


@router.get("/workflows")
async def list_workflows(pid: int, request: Request):
    rank, _ = await access(request, pid)
    async with db_session(fenced=False) as session:
        rows = list(await session.scalars(select(WorkflowInstance).where(WorkflowInstance.project_id == pid)
                                          .order_by(WorkflowInstance.created_at.desc())))
        return {"can_edit": rank in {"owner", "editor"}, "items": [await workflows.detail(session, row) for row in rows]}


@router.post("/workflows")
async def create_workflow(pid: int, request: Request, body: workflows.WorkflowInput):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        row, replayed = await workflows.create(session, pid, body, actor)
        return {**await workflows.detail(session, row), "replayed": replayed}


@router.get("/workflows/{wid}")
async def workflow_detail(pid: int, wid: str, request: Request):
    await access(request, pid)
    async with db_session(fenced=False) as session:
        return await workflows.detail(session, await workflows.instance(session, pid, wid))


@router.post("/workflows/{wid}/stages")
async def create_stage(pid: int, wid: str, body: workflows.StageInput, request: Request):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        row, replayed = await workflows.add_stage(session, await workflows.instance(session, pid, wid), body, actor)
        return {"id": row.id, "state": row.state, "revision": row.revision, "replayed": replayed}


@router.post("/stages/{sid}/clarifications")
async def request_clarification(pid: int, sid: str, body: workflows.ClarificationInput, request: Request):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        row, replayed = await workflows.clarify(session, pid, sid, body, actor)
        return {"id": row.id, "state": row.state, "replayed": replayed}


@router.post("/todos/{tid}/answers")
async def answer_clarification(pid: int, tid: str, body: workflows.AnswerInput, request: Request):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        row, replayed = await workflows.answer(session, pid, tid, body, actor)
        return {"id": row.id, "state": row.state, "replayed": replayed}


@router.post("/workflows/{wid}/reconcile")
async def reconcile(pid: int, wid: str, request: Request):
    await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        row = await workflows.instance(session, pid, wid)
        return {"isolated": await workflows.recover_expired(session, row)}


@router.post("/actions/{aid}/resolution")
async def resolve_action(pid: int, aid: str, body: workflows.ActionResolution, request: Request):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        row = await workflows.resolve_action(session, pid, aid, body, actor)
        return {"id": row.id, "state": row.state, "protected": row.protected}


@router.post("/stages/{sid}/recovery")
async def resolve_recovery(pid: int, sid: str, body: workflows.RecoveryInput, request: Request):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        row = await workflows.resolve_recovery(session, pid, sid, body, actor)
        return {"id": row.id, "state": row.state, "revision": row.revision}


@router.get("/contracts")
async def role_contracts(pid: int, request: Request):
    from app import agent_contracts as contracts

    await access(request, pid)
    from app.design_generation import DetailedDesign
    return {"protocol": "testpilot-agent-v1", "roles": [
        {"role": role, "modes": sorted(contracts.MODES[role]),
         "capabilities": [cap.model_dump() for cap in contracts.available(role)],
         "output_schema": (DetailedDesign if role == "design" else schema).model_json_schema(),
         "runtime_ready": role == "operation" or role in {"requirements", "design"} and get_settings().delivery_generation_enabled,
         "runtime_modes": {mode: (mode == "survey" or role == "operation" and mode == "execute" and get_settings().delivery_execution_enabled
                           or role == "verification" and mode == "verify" or role in {"requirements", "design"} and get_settings().delivery_generation_enabled)
                           for mode in contracts.MODES[role]}} for role, schema in contracts.OUTPUTS.items()],
         "model_calls_enabled": get_settings().delivery_generation_enabled, "browser_execution_enabled": get_settings().delivery_execution_enabled}


@router.post("/stages/{sid}/context-preview")
async def preview_context(pid: int, sid: str, request: Request):
    from app.workflow_context import build

    await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        row = await build(session, pid, sid)
        return {"id": row.id, "sha256": row.sha256, "payload": row.payload}


@router.get("/recycle-bin")
async def recycle_bin(pid: int, request: Request):
    from app.lifecycle import records

    rank, _ = await access(request, pid)
    async with db_session(fenced=False) as session:
        return {"can_edit": rank in {"owner", "editor"}, "items": await records(session, pid), "purge_enabled": False}


@router.get("/retention-preview")
async def retention_preview(pid: int, request: Request, kind: str, object_key: str):
    from app.lifecycle import preview

    await access(request, pid)
    async with db_session(fenced=False) as session:
        return await preview(session, pid, kind, object_key)


@router.post("/recycle-bin")
async def soft_delete(pid: int, body: DeleteInput, request: Request):
    from app.lifecycle import remove

    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        row = await remove(session, pid, body, actor)
        return {"id": row.id, "state": row.state, "revision": row.revision}


@router.post("/recycle-bin/{rid}/restore")
async def restore_deleted(pid: int, rid: str, body: RestoreInput, request: Request):
    from app.lifecycle import restore

    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        row = await restore(session, pid, rid, body, actor)
        return {"id": row.id, "state": row.state, "revision": row.revision}


@router.post("/recycle-bin/{rid}/purge")
async def purge_deleted(pid: int, rid: str, request: Request):
    from app.lifecycle import forbid_purge

    await access(request, pid, "owner")
    forbid_purge()


@router.get("/queue")
async def queue_status(pid: int, request: Request):
    from app.workflow_queue import status

    await access(request, pid)
    async with db_session(fenced=False) as session:
        return await status(session, pid)


@router.post("/queue/configuration")
async def queue_configuration(pid: int, body: CapacityInput, request: Request):
    from app.workflow_queue import configure

    await access(request, pid, "owner")
    await auth.require_admin(request)
    async with db_session(fenced=False) as session:
        row = await configure(session, body)
        return {"revision": row.revision, "configuration": row.configuration}


@router.post("/stages/{sid}/dispatch-fixture")
async def dispatch_fixture(pid: int, sid: str, body: FixtureInput, request: Request):
    from app.workflow_queue import enqueue

    await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        row = await enqueue(session, pid, sid, body)
        return {"id": row.id, "state": row.state, "generation": row.generation}


@router.post("/stages/{sid}/cancel")
async def cancel_stage(pid: int, sid: str, request: Request):
    from app.workflow_queue import cancel

    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        row = await cancel(session, pid, sid, actor)
        return {"id": row.id, "state": row.state, "reason": row.reason}
