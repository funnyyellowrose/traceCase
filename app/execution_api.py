"""Human execution controls; trusted evidence cannot be uploaded through this API."""
from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from pydantic import Field
from app import product_assets as a
from app import regression_scripts as scripts

from app import auth, execution_targets as targets, execution_runtime as runtime
from app.target_accounts import AccountInput
from app import execution_preparation as preparation
from app import execution_dag as dag
from app.execution_recovery import SupplementInput
from app.verification_explanation import ExplainInput
from app.db import db_session
from app.delivery_api import access
from app.models import ExecutionTarget, WorkflowTodo

router = APIRouter(prefix="/api/projects/{pid}/delivery", dependencies=[Depends(auth.require_user)])


@router.post("/execution-work/{sid}/explanations")
async def explain_work(pid: int, sid: str, body: ExplainInput, request: Request):
    _, actor = await access(request, pid, "editor")
    from app.verification_explanation import create
    from app.design_runtime import enqueue
    async with db_session(fenced=False) as session:
        row = await create(session, pid, sid, body, actor)
        ticket = await enqueue(session, pid, row.id)
        return {"stage_id": row.id, "dispatch_id": ticket.id}


@router.post("/execution-targets")
async def target_create(pid: int, body: targets.TargetInput, request: Request):
    _, actor = await access(request, pid, "owner")
    async with db_session(fenced=False) as session:
        row = await targets.create(session, pid, body, actor)
        return {"id": row.id, "environment_id": row.environment_id, "configuration": row.configuration, "revision": row.revision}


@router.get("/execution-targets")
async def target_list(pid: int, request: Request):
    rank, _ = await access(request, pid)
    async with db_session(fenced=False) as session:
        items = []
        for row in await session.scalars(select(ExecutionTarget).where(ExecutionTarget.project_id == pid)):
            await targets.refresh(session, row.environment_id)
            from app.execution_admission import CAPABILITIES
            items.append({"id": row.id, "environment_id": row.environment_id, "configuration": row.configuration,
                "revision": row.revision, "enabled": row.enabled, "capabilities": [cap.snapshot() for key, cap in CAPABILITIES.items()
                    if key[1].startswith(f"target.{row.id}.")]})
        return {"items": items, "can_manage_accounts": rank == "owner"}


@router.get("/execution-targets/{tid}/accounts")
async def target_accounts(pid: int, tid: str, request: Request):
    await access(request, pid, "owner")
    from app.target_accounts import present
    async with db_session(fenced=False) as session:
        row, _, target = await targets.load(session, pid, tid, check_authorization=False)
        return present(row, target)


@router.post("/execution-targets/{tid}/accounts")
async def maintain_target_account(pid: int, tid: str, body: AccountInput, request: Request):
    _, actor = await access(request, pid, "owner")
    from app.target_accounts import update
    async with db_session(fenced=False) as session:
        return await update(session, pid, tid, body, actor)


@router.post("/execution-targets/{tid}/sandbox-authorizations")
async def sandbox_authorization(pid: int, tid: str, body: targets.SandboxAuthorization, request: Request):
    _, actor = await access(request, pid, "owner")
    async with db_session(fenced=False) as session:
        row = await targets.authorize(session, pid, tid, body, actor)
        return {"id": row.id, "revision": row.revision, "configuration": row.configuration}


@router.post("/execution-targets/{tid}/revoke")
async def revoke_target(pid: int, tid: str, body: targets.RevokeAuthorization, request: Request):
    _, actor = await access(request, pid, "owner")
    async with db_session(fenced=False) as session:
        row = await targets.revoke(session, pid, tid, body, actor)
        return {"id": row.id, "revision": row.revision, "enabled": row.enabled}


@router.post("/execution-plans/{plan_id}/verify")
async def verify(pid: int, plan_id: str, body: runtime.VerifyInput, request: Request):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        row = await runtime.create(session, pid, plan_id, body, actor)
        from app.design_runtime import enqueue
        ticket = await enqueue(session, pid, row.id)
        return {"stage_id": row.id, "dispatch_id": ticket.id}


@router.get("/execution-work")
async def work_list(pid: int, request: Request):
    await access(request, pid)
    async with db_session(fenced=False) as session:
        from app.models import WorkflowStage
        rows = await session.scalars(select(WorkflowStage).where(WorkflowStage.work_project_id == pid)
            .order_by(WorkflowStage.work_created_at.desc()))
        return {"items": [{"id": row.id, "plan_id": row.work_plan_id, "case_version_id": row.work_case_version_id,
            "descriptor": row.work_descriptor, "result": row.work_result, "state": row.state, "revision": row.revision,
            "reason": row.reason, "attempt": row.attempt} for row in rows]}


@router.get("/evidence-todos")
async def evidence_todos(pid: int, request: Request):
    await access(request, pid)
    async with db_session(fenced=False) as session:
        from app.models import WorkflowStage, WorkflowInstance
        rows = await session.scalars(select(WorkflowTodo).join(WorkflowStage.id == WorkflowTodo.stage_id)
            .join(WorkflowInstance, WorkflowInstance.id == WorkflowStage.workflow_id)
            .where(WorkflowInstance.project_id == pid, WorkflowTodo.kind == "evidence"))
        return {"items": [{"id": r.id, "stage_id": r.stage_id, "revision": r.revision, "state": r.state,
            "question": r.question, "answer": r.answer, "candidates": r.candidates} for r in rows]}


@router.post("/evidence-todos/{tid}/answer")
async def evidence_answer(pid: int, tid: str, body: runtime.EvidenceNote, request: Request):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        row = await runtime.answer(session, pid, tid, body, actor)
        return {"id": row.id, "state": row.state, "answer": row.answer}


@router.post("/execution-plans/{plan_id}/bindings")
async def binding_create(pid: int, plan_id: str, body: preparation.BindingInput, request: Request):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        row = await preparation.create(session, pid, plan_id, body, actor)
        return {"id": row.id, "state": row.state, "namespace": row.namespace, "object_id": row.object_id, "service_id": row.service_id}


@router.get("/execution-bindings")
async def bindings(pid: int, request: Request):
    from app.models import ExecutionBinding
    await access(request, pid)
    async with db_session(fenced=False) as session:
        return {"items": [{"id": r.id, "plan_id": r.plan_id, "target_id": r.target_id, "case_version_id": r.case_version_id, "state": r.state,
            "namespace": r.namespace, "object_id": r.object_id, "initial_facts": r.initial_facts,
            "revision": r.revision, "consumers": r.consumers, "evidence_sealed": r.evidence_sealed,
            "history": r.history, "cleanup_blockers": await preparation.cleanup_reasons(session, r)}
            for r in await session.scalars(select(ExecutionBinding).where(ExecutionBinding.project_id == pid))]}


@router.post("/execution-bindings/{bid}/resolve")
async def binding_resolve(pid: int, bid: str, body: preparation.BindingResolution, request: Request):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        row = await preparation.resolve(session, pid, bid, body, actor)
        return {"id": row.id, "state": row.state, "object_id": row.object_id, "revision": row.revision}


@router.post("/execution-plans/{plan_id}/flows")
async def flow_create(pid: int, plan_id: str, body: dag.FlowInput, request: Request):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        row = await dag.create(session, pid, plan_id, body, actor)
        await dag.schedule(session)
        return {"id": row.id, "state": row.state, "revision": row.revision}


@router.post("/execution-plans/{plan_id}/execute")
async def execute_case(pid: int, plan_id: str, body: dag.SingleInput, request: Request):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        row = await dag.create_single(session, pid, plan_id, body, actor)
        return {"id": row.id, "state": row.state, "revision": row.revision}


@router.post("/execution-work/{sid}/regression-script")
async def save_script(pid: int, sid: str, body: scripts.SaveInput, request: Request):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        row = await scripts.save(session, pid, sid, body, actor)
        return {"id":row.id, **row.payload}


@router.get("/regression-scripts/{script_id}")
async def read_script(pid: int, script_id: str, request: Request):
    await access(request, pid)
    async with db_session(fenced=False) as session:
        row = await scripts.load(session, pid, script_id)
        return {"id":row.id, **row.payload}


@router.post("/regression-scripts/{script_id}/approve")
async def approve_script(pid: int, script_id: str, body: scripts.ApprovalInput, request: Request):
    _, actor = await access(request, pid, "owner")
    async with db_session(fenced=False) as session:
        row = await scripts.approve(session, pid, script_id, body, actor)
        return {"id":row.id, **row.payload}


class CompetitionCheck(a.Input):
    group_key: str = Field(min_length=1, max_length=100)


@router.post("/execution-flows/{fid}/competition-evaluate")
async def competition_evaluate(pid: int, fid: str, body: CompetitionCheck, request: Request):
    await access(request, pid, "editor")
    from app.competition_verification import record
    async with db_session(fenced=False) as session:
        return await record(session, pid, fid, body.group_key)


@router.get("/execution-flows")
async def flow_list(pid: int, request: Request):
    from app.models import ExecutionFlow, ExecutionNode
    await access(request, pid)
    async with db_session(fenced=False) as session:
        items = []
        for flow in await session.scalars(select(ExecutionFlow).where(ExecutionFlow.project_id == pid)):
            nodes = list(await session.scalars(select(ExecutionNode).where(ExecutionNode.flow_id == flow.id)))
            items.append({"id": flow.id, "state": flow.state, "revision": flow.revision, "plan_id": flow.plan_id,
                "nodes": [{"key": n.key, "state": n.state, "reason": n.reason, "stage_id": n.stage_id,
                    "outputs": n.outputs, "evidence_sealed": n.evidence_sealed} for n in nodes]})
        return {"items": items}


class ReleaseInput(runtime.a.Input):
    expected_revision: int


@router.post("/execution-work/{sid}/supplements")
async def supplement(pid: int, sid: str, request: Request, body: SupplementInput):
    from app.execution_recovery import create
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        row = await create(session, pid, sid, body, actor)
        from app.design_runtime import enqueue
        ticket = await enqueue(session, pid, row.id)
        return {"stage_id": row.id, "dispatch_id": ticket.id}


@router.get("/execution-evidence/{eid}")
async def evidence_get(pid: int, eid: str, request: Request):
    await access(request, pid)
    async with db_session(fenced=False) as session:
        values = await runtime.records(session, pid, [eid])
        return values[0].model_dump(mode="json")


@router.post("/execution-flows/{fid}/nodes/{key}/release")
async def flow_release(pid: int, fid: str, key: str, body: ReleaseInput, request: Request):
    await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        row = await dag.release_wait(session, pid, fid, key, body.expected_revision)
        await dag.schedule(session)
        return {"id": row.id, "revision": row.revision}


@router.post("/execution-flows/{fid}/abandon")
async def flow_abandon(pid: int, fid: str, body: ReleaseInput, request: Request):
    _, actor = await access(request, pid, "editor")
    async with db_session(fenced=False) as session:
        row = await dag.abandon(session, pid, fid, body.expected_revision, actor)
        return {"id": row.id, "state": row.state, "revision": row.revision}
