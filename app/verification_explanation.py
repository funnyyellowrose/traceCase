"""One bounded, read-only model explanation; deterministic reports remain authoritative."""
import json
from typing import Literal

from pydantic import Field
from sqlalchemy import select

from app import product_assets as a, execution_runtime as runtime, workflows as w
from app.db import db_session
from app.models import WorkflowStage, PlanCheck


class ExplainInput(a.Input):
    request_key: str = Field(min_length=8, max_length=100)


class Suggestion(a.Input):
    kind: Literal["read_business_facts", "new_independent_test"]
    reason: str = Field(min_length=1, max_length=1000)


class Explanation(a.Input):
    summary: str = Field(min_length=1, max_length=4000)
    evidence_ids: list[str] = Field(max_length=100)
    limitations: list[str] = Field(max_length=30)
    suggestions: list[Suggestion] = Field(max_length=3)


def parse(content, allowed):
    a.require(isinstance(content, str) and len(content) <= 20000, "EXPLANATION_RESPONSE_TOO_LARGE")
    result = Explanation.model_validate(json.loads(content))
    a.require(set(result.evidence_ids) <= set(allowed), "EXPLANATION_EVIDENCE_OUTSIDE_REPORT", 403)
    a.require(all(len(value) <= 1000 for value in result.limitations), "EXPLANATION_LIMITATION_TOO_LARGE", 422)
    return result.model_dump(mode="json")


async def create(session, pid, sid, body, actor):
    from app.config import get_settings
    a.require(get_settings().delivery_generation_enabled, "DELIVERY_GENERATION_DISABLED", 423)
    await a.lock_scope(session, pid)
    work, task, flow, _, _, _, _ = await runtime.validate(session, pid, sid)
    a.require(not work.work_descriptor.get("origin_stage_id") and work.work_result and work.work_result.get("check_id"), "EXPLANATION_REQUIRES_ORIGINAL_REPORT")
    a.require(task.state in {"completed", "waiting_human", "blocked", "needs_verification"}, "ORIGINAL_EXECUTION_NOT_SETTLED")
    report = await session.get(PlanCheck, work.work_result["check_id"])
    a.require(report is not None and report.sha256 == a.digest(report.payload), "ORIGINAL_REPORT_CHANGED")
    prior = [r for r in await session.scalars(select(WorkflowStage).where(WorkflowStage.work_project_id == pid))
        if r.work_descriptor.get("explanation_origin") == sid]
    request_key = "explain:" + a.digest(body.request_key)
    existing = next((r for r in prior if r.work_descriptor.get("explanation_request_key") == request_key), None)
    if existing:
        a.require(existing.work_descriptor["original_report_sha256"] == report.sha256, "EXPLANATION_ORIGINAL_REPORT_CHANGED")
        return existing
    a.require(len(prior) < 2, "EXPLANATION_COUNT_EXHAUSTED")
    row = await runtime.create(session, pid, work.work_plan_id, runtime.VerifyInput(case_version_id=work.work_case_version_id,
        target_id=work.work_descriptor["target_id"], object_id=work.work_descriptor["object_id"], namespace=work.work_descriptor["namespace"],
        request_key=request_key), actor, extra={"workflow_id": flow.id, "explanation_origin": sid,
            "explanation_request_key": request_key, "original_report_id": report.id, "original_report_sha256": report.sha256})
    from app.models import WorkflowBudget
    child = await session.get(WorkflowStage, row.id)
    budget = await session.get(WorkflowBudget, row.id)
    limits = {**budget.limits, "max_calls": 1}
    budget.limits = limits
    child.contract = {**child.contract, "limits": limits}
    child.contract_sha256 = a.digest(child.contract)
    return row


async def run(pid, sid, owner):
    from app.workflow_model import complete
    from app.config import get_settings
    a.require(get_settings().delivery_generation_enabled, "DELIVERY_GENERATION_DISABLED", 423)
    async with db_session(fenced=False) as session:
        work, task, _, _, _, _, _ = await runtime.validate(session, pid, sid)
        w.owned(task, owner)
        report = await session.get(PlanCheck, work.work_descriptor["original_report_id"])
        a.require(report is not None and report.sha256 == a.digest(report.payload)
            == work.work_descriptor["original_report_sha256"], "ORIGINAL_REPORT_CHANGED")
        original = report.payload["report"]
        allowed = original["evidence_ids"]
        instructions = {"instruction": "Return only JSON matching output_schema. Explain the frozen deterministic report in Chinese. "
            "Never change its verdict, approve a case, confirm or close a defect. Cite only supplied evidence IDs. "
            "No tools or business actions are available. Later readback cannot prove historical responses, page state or request overlap. "
            "Suggestions are proposals only and do not execute anything.", "output_schema": Explanation.model_json_schema(),
            "original_report": original, "authority": "deterministic_report", "read_only": True}
    content = await complete(pid, sid, owner, max_output_tokens=2500, generation_input=instructions)
    explanation = parse(content, allowed)
    async with db_session(fenced=False) as session:
        work, task, flow, _, _, _, _ = await runtime.validate(session, pid, sid)
        w.owned(task, owner)
        result = {"kind": "explanation", "original_report_id": work.work_descriptor["original_report_id"],
            "original_report_sha256": work.work_descriptor["original_report_sha256"], "changes_verdict": False,
            "automatic_supplement": False, **explanation}
        work.work_result = result
        await w.transition(session, task, "completed", "system:verification-explanation", flow, expected=task.revision,
            owner=owner, output={"kind": "explanation", "content": result, "formal_approval": False})
        return result
