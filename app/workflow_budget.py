"""Persistent workflow/stage accounting. Reserve before I/O; uncertain calls stay charged."""
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.agent_contracts import Limits
from app.models import WorkflowBudget, WorkflowModelCall, WorkflowContext
from app.product_assets import digest, identity, require


def defaults():
    return Limits(max_calls=40, max_tokens=128000, max_steps=200,
                  deadline=datetime.now(UTC) + timedelta(days=1))


async def initialize(session, workflow, limits):
    row = WorkflowBudget(id=workflow.id, workflow_id=workflow.id,
                         limits=limits.model_dump(mode="json"), calls=0, tokens=0, reserved=0)
    session.add(row)
    await session.flush()
    return row


async def scopes(session, workflow, task=None):
    total = await session.get(WorkflowBudget, workflow.id)
    require(total is not None, "WORKFLOW_BUDGET_NOT_CONFIGURED")
    result = [total]
    if task is not None:
        stage = await session.get(WorkflowBudget, task.id)
        require(stage is not None, "STAGE_BUDGET_NOT_CONFIGURED")
        result.append(stage)
    return result


async def add_stage(session, workflow, task, limits):
    total = (await scopes(session, workflow))[0]
    parent = Limits.model_validate(total.limits)
    require(limits.max_calls <= parent.max_calls and limits.max_tokens <= parent.max_tokens
            and limits.max_steps <= parent.max_steps and limits.deadline <= parent.deadline,
            "STAGE_LIMIT_EXCEEDS_WORKFLOW", 422)
    session.add(WorkflowBudget(id=task.id, workflow_id=workflow.id, stage_id=task.id,
                limits=limits.model_dump(mode="json"), calls=0, tokens=0, reserved=0))
    await session.flush()


async def check(session, workflow, task):
    for budget in await scopes(session, workflow, task):
        limits = Limits.model_validate(budget.limits)
        require(limits.deadline > datetime.now(UTC), "WORKFLOW_DEADLINE_EXCEEDED")
    return await scopes(session, workflow, task)


async def reserve(session, pid, sid, owner, *, request_key, allowance, context_id):
    from app import workflows as w
    from app.config import get_settings

    require(type(allowance) is int and allowance > 0, "TOKEN_ALLOWANCE_INVALID", 422)
    if get_settings().enable_delivery_queue:
        from app.workflow_queue import reserve_model_capacity
        await reserve_model_capacity(session, allowance)

    await w.lock_project(session, pid)
    task, workflow = await w.stage(session, pid, sid)
    w.owned(task, owner)
    await w.validate_inputs(session, task, pid)
    require(isinstance(request_key, str) and 8 <= len(request_key) <= 100, "CALL_REQUEST_KEY_INVALID", 422)
    context = await session.get(WorkflowContext, context_id)
    require(context is not None and context.stage_id == sid and context.attempt == task.attempt,
            "CONTEXT_OUTSIDE_CURRENT_ATTEMPT", 403)
    require(context.sha256 == digest(context.payload), "CONTEXT_HASH_CHANGED")
    prior = await session.scalar(select(WorkflowModelCall).where(WorkflowModelCall.request_key == request_key))
    require(prior is None, "MODEL_CALL_ALREADY_RESERVED_DO_NOT_REPLAY")
    for budget in await check(session, workflow, task):
        limits = Limits.model_validate(budget.limits)
        require(budget.calls < limits.max_calls and budget.tokens + budget.reserved + allowance <= limits.max_tokens,
                "MODEL_SHARED_BUDGET_EXHAUSTED")
        budget.calls += 1
        budget.reserved += allowance
    row = WorkflowModelCall(id=identity(), stage_id=sid, owner=owner, request_key=request_key,
        fingerprint=digest({"stage": sid, "context": context.sha256, "allowance": allowance}),
        allowance=allowance, context_id=context.id, state="reserved")
    session.add(row)
    await session.flush()
    w.event(session, workflow, "model_call_reserved", "system:budget", {"call_id": row.id, "allowance": allowance}, task)
    return row


async def settle(session, pid, call_id, owner, used_tokens):
    from app import workflows as w

    await w.lock_project(session, pid)
    call = await session.get(WorkflowModelCall, call_id)
    require(call is not None, "MODEL_CALL_NOT_FOUND", 404)
    task, workflow = await w.stage(session, pid, call.stage_id)
    w.owned(task, owner)
    require(call.owner == owner and call.state == "reserved", "MODEL_CALL_OWNERSHIP_LOST")
    valid = type(used_tokens) is int and 0 <= used_tokens <= call.allowance
    charge = used_tokens if valid else call.allowance
    for budget in await scopes(session, workflow, task):
        budget.reserved -= call.allowance
        budget.tokens += charge
    call.used_tokens = used_tokens if valid else None
    call.state = "settled" if valid else "unknown"
    w.event(session, workflow, "model_call_settled", "system:budget",
            {"call_id": call.id, "state": call.state, "charged_tokens": charge}, task)
    return call


async def status(session, workflow):
    rows = list(await session.scalars(select(WorkflowBudget).where(WorkflowBudget.workflow_id == workflow.id)))
    return [{"scope": "stage" if b.stage_id else "workflow", "stage_id": b.stage_id,
             "limits": b.limits, "calls": b.calls, "tokens": b.tokens, "reserved_tokens": b.reserved} for b in rows]
