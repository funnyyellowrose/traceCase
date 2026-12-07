"""Human operations for survey grants, generated drafts and execution admission."""
import hashlib
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import Field
from sqlalchemy import select

from app import auth, product_assets as a, survey, workflows as w
from app.db import db_session
from app.delivery_api import access
from app.models import Environment, Project, SurveyGrant, SurveyCapture
from app import design_issues as issues, design_drafts as drafts
from app import execution_admission as admission
from app.execution_preflight import PreflightInput
from app.design_batches import BatchInput, RevisionInput

router = APIRouter(prefix="/api/projects/{pid}/delivery", dependencies=[Depends(auth.require_user)])


@router.post("/design-batches")
async def create_design_batch(pid: int, request: Request, body: BatchInput):
    _, actor = await access(request, pid, "editor")
    from app.design_batches import create
    async with db_session(fenced=False) as session:
        return await create(session, pid, body, actor)


@router.get("/design-batches")
async def design_batches(pid: int, request: Request):
    await access(request, pid)
    from app.models import WorkflowEvent, WorkflowInstance
    from app.design_batches import detail
    async with db_session(fenced=False) as session:
        ids = list(await session.scalars(select(WorkflowEvent.workflow_id).join(WorkflowInstance,
            WorkflowInstance.id == WorkflowEvent.workflow_id).where(WorkflowInstance.project_id == pid,
            WorkflowEvent.event == "design_batch_created").order_by(WorkflowEvent.created_at.desc())))
        return {"items": [await detail(session, pid, bid) for bid in ids]}


@router.get("/design-batches/{bid}")
async def design_batch(pid: int, bid: str, request: Request):
    await access(request, pid)
    from app.design_batches import detail
    async with db_session(fenced=False) as session:
        return await detail(session, pid, bid)


@router.post("/design-batches/{bid}/revisions")
async def revise_design_batch(pid: int, bid: str, request: Request, body: RevisionInput):
    _, actor = await access(request, pid, "editor")
    from app.design_batches import revise
    async with db_session(fenced=False) as session:
        return await revise(session, pid, bid, body, actor)


@router.post("/design-batches/{bid}/dispatch")
async def dispatch_design_batch(pid: int, bid: str, request: Request):
    _, actor = await access(request, pid, "editor")
    from app.design_batches import dispatch
    async with db_session(fenced=False) as session:
        return await dispatch(session, pid, bid, actor)


@router.get("/semantic-coverage")
async def semantic_coverage(pid: int, request: Request):
    await access(request, pid)
    from app.semantic_coverage import matrix
    async with db_session(fenced=False) as session:
        return await matrix(session, pid)


@router.post("/preflight")
async def preflight(pid: int, request: Request, body: PreflightInput):
    await access(request, pid)
    from app.execution_preflight import check
    async with db_session(fenced=False) as session:
        return await check(session, pid, body)


class EnvironmentInput(a.Input):
    name: str = Field(min_length=1, max_length=100)
    base_url: str = Field(min_length=1, max_length=2048)
    roles: list[str] = Field(min_length=1, max_length=30)


@router.get("/environments")
async def environments(pid: int, request: Request):
    await access(request, pid)
    async with db_session(fenced=False) as session:
        project = await session.get(Project, pid)
        from app.models import ExecutionTarget
        from app.execution_targets import load
        items = []
        for row in await session.scalars(select(Environment).where(Environment.project_id == pid)):
            target = await session.scalar(select(ExecutionTarget).where(ExecutionTarget.environment_id == row.id,
                ExecutionTarget.project_id == pid, ExecutionTarget.enabled == True))
            metadata = None
            if target:
                _, adapter, config = await load(session, pid, target.id, check_authorization=False)
                metadata = {"id": target.id, "adapter": config["adapter"], "build_id": config["build_id"],
                    "roles": sorted(config["secrets"]["roles"]),
                    "accounts": [{"reference": reference, "role": account["role"]}
                        for reference, account in sorted(config["secrets"].get("accounts", {}).items())],
                    "design_bindings": getattr(adapter, "design_bindings", {})}
            items.append({"id": row.id, "name": row.name, "base_url": row.base_url,
                "roles": metadata["roles"] if metadata else project.roles, "target": metadata})
        return {"roles": project.roles, "items": items}


@router.post("/environments")
async def create_environment(pid: int, body: EnvironmentInput, request: Request):
    await access(request, pid, "owner")
    survey.origin(body.base_url)
    a.require(len(body.roles) == len(set(body.roles)) and all(0 < len(v.strip()) <= 60 for v in body.roles), "TARGET_ROLE_INVALID", 422)
    async with db_session(fenced=False) as session:
        await w.lock_project(session, pid)
        project = await session.get(Project, pid)
        project.roles = sorted(set(project.roles or []) | set(body.roles))
        row = Environment(project_id=pid, name=body.name, base_url=body.base_url)
        session.add(row)
        await session.flush()
        return {"id": row.id, "name": row.name, "base_url": row.base_url}


@router.post("/survey-grants")
async def create_grant(pid: int, body: survey.GrantInput, request: Request):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        row = await survey.create_grant(session, pid, body, actor)
        return {"id": row.id, "sha256": row.sha256, "payload": row.payload}


class TargetSurveyGrantInput(a.Input):
    target_id: str
    target_role: str = Field(min_length=1, max_length=60)
    account_ref: str | None = None
    namespace: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    views: list[Literal["orders", "create_form"]] = Field(default_factory=lambda: ["orders"], min_length=1, max_length=2)
    safe_get_attested: bool
    login_authorized: bool
    expires_at: datetime
    reason: str = Field(min_length=1, max_length=2000)


@router.post("/target-survey-grants")
async def target_survey_grant(pid: int, body: TargetSurveyGrantInput, request: Request):
    _, actor = await access(request, pid, "editor")
    a.require(body.login_authorized, "SURVEY_LOGIN_AUTHORIZATION_REQUIRED", 422)
    from app.execution_targets import load, select_account
    async with db_session(fenced=False) as session:
        target_row, adapter, target = await load(session, pid, body.target_id, check_authorization=False)
        account = select_account(target, body.target_role, body.account_ref)
        policy = adapter.browser_policy(target, {"object_id": "catalog"}, None)
        base = target["origin"]
        grant = survey.GrantInput(environment_id=target_row.environment_id, target_role=body.target_role,
            collector="installed_order_dom", target_id=target_row.id, namespace=body.namespace, account_ref=body.account_ref,
            read_urls=[base], views=body.views, safe_get_attested=body.safe_get_attested,
            identity_selector=policy["identity_selector"], identity_text=account["username"], expires_at=body.expires_at, reason=body.reason,
            login=survey.Login(page_url=base, submit_url=base + policy["login_path"], username_selector=policy["username_selector"],
                password_selector=policy["password_selector"], submit_selector=policy["login_selector"],
                username=account["username"], password=account["password"]))
        row = await survey.create_grant(session, pid, grant, actor)
        return {"id": row.id, "sha256": row.sha256, "payload": row.payload}


@router.get("/survey-grants")
async def grants(pid: int, request: Request):
    await access(request, pid)
    async with db_session(fenced=False) as session:
        return {"items": [{"id": row.id, "sha256": row.sha256, "payload": row.payload, "revoked": row.revoked}
            for row in await session.scalars(select(SurveyGrant).where(SurveyGrant.project_id == pid).order_by(SurveyGrant.created_at.desc()))]}


@router.post("/survey-grants/{gid}/revoke")
async def revoke_grant(pid: int, gid: str, request: Request):
    await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        await w.lock_project(session, pid)
        row = await session.get(SurveyGrant, gid)
        a.require(row is not None and row.project_id == pid, "SURVEY_GRANT_NOT_IN_PROJECT", 404)
        if not row.revoked:
            row.revoked = True
        return {"id": gid, "revoked": True}


@router.post("/stages/{sid}/dispatch")
async def dispatch(pid: int, sid: str, request: Request):
    from app.design_runtime import enqueue
    await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        row = await enqueue(session, pid, sid)
        return {"id": row.id, "state": row.state, "generation": row.generation}


@router.get("/stages/{sid}/captures")
async def captures(pid: int, sid: str, request: Request):
    await access(request, pid)
    async with db_session(fenced=False) as session:
        return {"items": await survey.captures(session, pid, sid)}


@router.get("/survey-captures/{cid}/screenshot")
async def screenshot(pid: int, cid: str, request: Request):
    await access(request, pid)
    async with db_session(fenced=False) as session:
        row = await session.get(SurveyCapture, cid)
        a.require(row is not None, "SURVEY_CAPTURE_NOT_FOUND", 404)
        await w.stage(session, pid, row.stage_id)
        a.require(hashlib.sha256(row.screenshot).hexdigest() == row.screenshot_sha256, "SURVEY_EVIDENCE_CHANGED")
        return Response(row.screenshot, media_type="image/png", headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@router.get("/stages/{sid}/model-responses")
async def model_responses(pid: int, sid: str, request: Request):
    from app.design_generation import responses
    await access(request, pid)
    async with db_session(fenced=False) as session:
        return {"items": await responses(session, pid, sid)}


@router.post("/stages/{sid}/adopt-drafts")
async def adopt_drafts(pid: int, sid: str, body: drafts.PublishInput, request: Request):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        return await drafts.publish(session, pid, sid, body, actor)


@router.post("/stages/{sid}/issues")
async def create_issue(pid: int, sid: str, body: issues.IssueInput, request: Request):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        return issues.present(await issues.create(session, pid, sid, body, actor))


@router.get("/design-issues")
async def list_issues(pid: int, request: Request):
    from app.models import DesignIssue
    await access(request, pid)
    async with db_session(fenced=False) as session:
        return {"items": [issues.present(row) for row in await session.scalars(select(DesignIssue).where(
            DesignIssue.project_id == pid).order_by(DesignIssue.created_at.desc()))]}


@router.post("/design-issues/{iid}/answers")
async def answer_issue(pid: int, iid: str, body: issues.AnswerInput, request: Request):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        return issues.present(await issues.answer(session, pid, iid, body, actor))


@router.post("/design-issues/{iid}/classification")
async def classify_issue(pid: int, iid: str, body: issues.ClassificationInput, request: Request):
    _, actor = await access(request, pid, "owner")
    async with db_session(fenced=False) as session:
        return issues.present(await issues.classify_legacy(session, pid, iid, body, actor))


@router.get("/coverage")
async def coverage(pid: int, request: Request):
    from app.models import ProductAsset, ProductVersion
    from app.test_design import case_plan, coverage as summarize
    await access(request, pid)
    async with db_session(fenced=False) as session:
        cases = []
        for value, asset in (await session.execute(select(ProductVersion, ProductAsset).join(ProductAsset,
                ProductAsset.id == ProductVersion.asset_id).where(ProductAsset.project_id == pid,
                ProductAsset.kind == "case", ProductVersion.number == ProductAsset.revision))).all():
            from app.lifecycle import is_deleted
            if not await is_deleted(session, pid, "asset", asset.id) and value.content.get("schema_version") in {"functional-case-v1", "functional-case-v2"}:
                review = await a.latest_review(session, value.id)
                if review and review.decision == "approved":
                    cases.append((value.id, case_plan(value.content)))
        return {"rule_scenarios": summarize(cases), "reviewed_case_count": len(cases)}


@router.post("/execution-plans")
async def create_plan(pid: int, body: admission.PlanInput, request: Request):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        return await admission.present(session, await admission.create(session, pid, body, actor))


@router.get("/execution-plans")
async def plans(pid: int, request: Request):
    from app.models import ExecutionPlan
    await access(request, pid)
    async with db_session(fenced=False) as session:
        return {"items": [await admission.present(session, row) for row in await session.scalars(select(ExecutionPlan).where(
            ExecutionPlan.project_id == pid).order_by(ExecutionPlan.created_at.desc()))]}


@router.get("/execution-plans/{plan_id}")
async def read_plan(pid: int, plan_id: str, request: Request):
    await access(request, pid)
    async with db_session(fenced=False) as session:
        return await admission.present(session, await admission.load(session, pid, plan_id))


class CheckInput(a.Input):
    phase: str = Field(pattern=r"^(start|recover|capability_call)$", default="start")


class RetryStageInput(a.Input):
    expected_revision: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=2000)
    request_key: str = Field(min_length=8, max_length=100)


@router.post("/stages/{sid}/retry")
async def retry_stage(pid: int, sid: str, body: RetryStageInput, request: Request):
    from app.models import WorkflowEvent
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        await w.lock_project(session, pid)
        task, flow = await w.stage(session, pid, sid)
        fingerprint = a.digest({"body": body.model_dump(), "actor": actor})
        for row in await session.scalars(select(WorkflowEvent).where(WorkflowEvent.stage_id == sid, WorkflowEvent.event == "stage_retry_requested")):
            if row.data["request_key"] == body.request_key:
                a.require(row.data["fingerprint"] == fingerprint, "IDEMPOTENCY_KEY_REUSED")
                return {"id": sid, "state": task.state, "replayed": True}
        a.require(task.state in {"blocked", "failed", "cancelled"} and task.revision == body.expected_revision,
            "STAGE_REVISION_CONFLICT")
        envelope = await w.validate_inputs(session, task, pid)
        w.contracts.check_deadline(envelope)
        w.contracts.verify_capabilities(envelope)
        await w.transition(session, task, "queued", actor, flow, expected=task.revision)
        w.event(session, flow, "stage_retry_requested", actor, {"request_key": body.request_key, "fingerprint": fingerprint, "reason": body.reason}, task)
        return {"id": sid, "state": task.state, "replayed": False}


@router.post("/execution-plans/{plan_id}/check")
async def check_plan(pid: int, plan_id: str, body: CheckInput, request: Request):
    _, actor = await access(request, pid, "editor")
    return await admission.check(pid, plan_id, actor, phase=body.phase)


@router.get("/change-impacts")
async def change_impacts(pid: int, request: Request):
    from app.models import ChangeImpact
    await access(request, pid)
    async with db_session(fenced=False) as session:
        return {"items": [{"id": row.id, "sha256": row.sha256, "payload": row.payload} for row in await session.scalars(
            select(ChangeImpact).where(ChangeImpact.project_id == pid).order_by(ChangeImpact.created_at.desc()))]}
