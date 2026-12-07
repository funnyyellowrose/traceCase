"""Project-scoped, human-confirmed creation of requirement-derived test cases."""
import asyncio
import time
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select, update

from app import auth, requirement_drafts as d
from app.config import get_settings
from app.db import db_session
from app.knowledge import KnowledgeError
from app.models import KnowledgeDocument, RequirementDraft, TestCase

router = APIRouter(prefix="/api/projects/{pid}/requirement-drafts", dependencies=[Depends(auth.require_user)])
_generation = asyncio.Semaphore(2)


async def access(request, pid, role="viewer", *, enabled=False):
    from app.api import _project_access
    actual_role = await _project_access(request, pid, role)
    if enabled and not (get_settings().enable_requirement_drafts and get_settings().enable_knowledge):
        raise HTTPException(404, "REQUIREMENT_DRAFTS_DISABLED")
    return actual_role


async def find(session, pid, identity):
    row = await session.get(RequirementDraft, identity)
    if not row or row.project_id != pid:
        raise HTTPException(404, "DRAFT_NOT_FOUND")
    return row


async def stale(session, row):
    for selected in row.documents:
        doc = await session.get(KnowledgeDocument, selected["id"])
        if not doc or doc.project_id != row.project_id or doc.status != "ready" or doc.version != selected["version"] or doc.sha256 != selected["sha256"]:
            return True
    return False


@router.get("")
async def listing(pid: int, request: Request):
    role = await access(request, pid)
    async with db_session(fenced=False) as session:
        rows = (await session.scalars(select(RequirementDraft).where(RequirementDraft.project_id == pid)
                                     .order_by(RequirementDraft.created_at.desc()).limit(100))).all()
        return {"enabled": get_settings().enable_requirement_drafts and get_settings().enable_knowledge,
                "can_edit": role in {"editor", "owner"}, "items": [d.present(row, stale=await stale(session, row)) for row in rows]}


@router.post("")
async def generate(pid: int, request: Request, body: d.GenerateInput):
    await access(request, pid, "editor", enabled=True)
    started = time.monotonic()
    try:
        async with asyncio.timeout(65), _generation:
            documents, retrieval = await d.retrieve(pid, body)
            sources = retrieval["sources"]
            content, metrics = None, {"model": None, "input_tokens": 0, "output_tokens": 0, "cost": None}
            if sources:
                content, metrics = await d.generate(body.scope, sources)
                content = d.validate_content(content, sources)
            metrics.update(latency_ms=round((time.monotonic() - started) * 1000),
                           retrieval_latency_ms=retrieval["latency_ms"], mode=body.mode, query_id=retrieval["query_id"],
                           generated_content=content.model_dump() if content else {})
            async with db_session(fenced=False) as session:
                await d.lock_documents(session, pid, documents)
                row = RequirementDraft(id=uuid4().hex, project_id=pid, scope=body.scope, documents=documents,
                    sources=sources, content=content.model_dump() if content else {}, metrics=metrics,
                    status="draft" if content else "insufficient_evidence")
                session.add(row)
                await session.flush()
                return d.present(row)
    except KnowledgeError as exc:
        raise HTTPException(exc.status, exc.code) from None
    except TimeoutError:
        raise HTTPException(504, "DRAFT_GENERATION_TIMEOUT") from None
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(502, "DRAFT_GENERATION_FAILED") from None


@router.get("/{identity}")
async def detail(pid: int, identity: str, request: Request):
    await access(request, pid)
    async with db_session(fenced=False) as session:
        row = await find(session, pid, identity)
        return d.present(row, stale=await stale(session, row))


@router.put("/{identity}")
async def edit(pid: int, identity: str, request: Request, body: d.EditInput):
    await access(request, pid, "editor", enabled=True)
    async with db_session(fenced=False) as session:
        row = await find(session, pid, identity)
        await d.lock_documents(session, pid, row.documents)
        content = d.validate_content(body.content, row.sources)
        changed = await session.execute(update(RequirementDraft).execution_options(synchronize_session=False).where(
            RequirementDraft.id == identity, RequirementDraft.revision == body.revision, RequirementDraft.status == "draft"
        ).values(content=content.model_dump(), revision=body.revision + 1))
        if not changed.rowcount:
            raise HTTPException(409, "DRAFT_REVISION_OR_STATE_CHANGED")
    return {"revision": body.revision + 1}


@router.post("/{identity}/reject")
async def reject(pid: int, identity: str, request: Request, revision: int):
    await access(request, pid, "editor", enabled=True)
    user = await auth.current_user(request)
    async with db_session(fenced=False) as session:
        await find(session, pid, identity)
        changed = await session.execute(update(RequirementDraft).where(RequirementDraft.id == identity,
            RequirementDraft.revision == revision, RequirementDraft.status.in_(["draft", "insufficient_evidence"]))
            .values(status="rejected", revision=revision + 1, review=d.review_event(user, {})))
        if not changed.rowcount:
            raise HTTPException(409, "DRAFT_REVISION_OR_STATE_CHANGED")
    return {"status": "rejected"}


@router.post("/{identity}/confirm")
async def confirm(pid: int, identity: str, request: Request, body: d.ReviewInput):
    await access(request, pid, "editor", enabled=True)
    user = await auth.current_user(request)
    if not body.confirmed:
        raise HTTPException(422, "DRAFT_HUMAN_REVIEW_REQUIRED")
    async with db_session(fenced=False) as session:
        row = await find(session, pid, identity)
        if row.status == "accepted" and body.revision == row.revision - 1 and (row.review or {}).get("decisions") == body.decisions:
            return {"case_id": row.case_id, "status": "accepted", "replayed": True}
        if row.status != "draft" or row.revision != body.revision:
            raise HTTPException(409, "DRAFT_REVISION_OR_STATE_CHANGED")
        content = d.validate_content(d.DraftContent.model_validate(row.content), row.sources)
        items = d.statements(content)
        if content.questions or set(body.decisions) != {item.id for item in items}:
            raise HTTPException(422, "DRAFT_UNRESOLVED_REVIEW_ITEMS")
        for item in items:
            expected = "source_supported" if item.basis == "source_requirement" and item.citations else "suggestion_accepted"
            if body.decisions[item.id] != expected:
                raise HTTPException(422, "DRAFT_REVIEW_BASIS_MISMATCH")
        await d.lock_documents(session, pid, row.documents)
        event = d.review_event(user, body.decisions)
        event["edited"] = row.content != row.metrics.get("generated_content", row.content)
        changed = await session.execute(update(RequirementDraft).execution_options(synchronize_session=False).where(
            RequirementDraft.id == identity, RequirementDraft.revision == body.revision, RequirementDraft.status == "draft"
        ).values(status="accepted", revision=body.revision + 1, review=event))
        if not changed.rowcount:
            raise HTTPException(409, "DRAFT_REVISION_OR_STATE_CHANGED")
        from app.api import _next_case_key
        case = TestCase(project_id=pid, case_key=await _next_case_key(session, pid), name=content.name,
            prompt="\n".join([content.objective.text, *[x.text for x in content.steps],
                              *[f"负向边界：{x.text}" for x in content.negative_boundaries]]),
            expected="\n".join(x.text for x in content.expected), preconditions="\n".join(x.text for x in content.preconditions),
            steps=[{"action": x.text, "expected": ""} for x in content.steps],
            references=f"requirement-draft:{identity}", tags=["requirement-reviewed"], status="draft", enabled=False)
        session.add(case)
        await session.flush()
        await session.execute(update(RequirementDraft).where(RequirementDraft.id == identity).values(case_id=case.id))
        return {"case_id": case.id, "status": "accepted", "replayed": False}
