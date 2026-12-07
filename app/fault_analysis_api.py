"""Authorized, idempotent analysis transitions."""

import asyncio
from functools import wraps
from typing import Literal
from weakref import WeakValueDictionary

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import update

from app import auth
from app.config import get_settings
from app.db import db_session
from app.models import Run, RunResult

router = APIRouter(
    prefix="/api/results/{rid}/fault-analysis", dependencies=[Depends(auth.require_user)]
)
_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()


def serialized(fn):
    """Avoid duplicate local model calls; SQL revisions fence cross-process writes."""

    @wraps(fn)
    async def wrapped(rid, *args, **kwargs):
        lock = _locks.setdefault(rid, asyncio.Lock())
        try:
            await asyncio.wait_for(lock.acquire(), 2)
        except TimeoutError:
            raise HTTPException(409, "FAULT_ANALYSIS_BUSY") from None
        try:
            return await fn(rid, *args, **kwargs)
        finally:
            lock.release()

    return wrapped


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=1)
    observation: Literal[
        "model",
        "browser",
        "judge",
        "execution",
        "assertion",
        "unknown",
        "website",
        "agent",
        "infrastructure",
    ]


class AnalysisOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["rules", "single", "parallel"] = "rules"
    budget: Literal["equal", "extra"] = "equal"


class DeepenOptions(AnalysisOptions):
    revision: int = Field(ge=1)
    mode: Literal["single", "parallel"] = "single"


async def authorized(s, rid, request, role, *, historical=False):
    from app.api import _project_access

    if not get_settings().enable_fault_analysis:
        previous = await analysis(s, rid) if historical else None
        if previous is None or previous.fault_version != 2:
            raise HTTPException(404, "FAULT_ANALYSIS_DISABLED")
    row = await s.get(RunResult, rid)
    run = await s.get(Run, row.run_id) if row else None
    if run is None:
        raise HTTPException(404, "RESULT_NOT_FOUND")
    await _project_access(request, run.project_id, role)
    if row.status not in {"failed", "error"} or run.status not in {
        "completed",
        "failed",
        "cancelled",
    }:
        raise HTTPException(409, "FAULT_ANALYSIS_REQUIRES_TERMINAL_FAILURE")
    return row


async def analysis(session, rid):
    row = await session.get(RunResult, rid, populate_existing=True)
    return row if row is not None and row.fault_revision is not None else None


def present(row):
    return {**row.fault_view, "revision": row.fault_revision, "version": row.fault_version} if row else None


async def preserve_legacy(session, row, result):
    from app.analysis_checkpoint import archive_legacy
    run = await session.get(Run, result.run_id)
    try:
        await asyncio.to_thread(archive_legacy, run.project_id, row.id, row.fault_version,
            row.fault_revision, row.fault_checkpoint, row.fault_view)
    except (OSError, ValueError):
        raise HTTPException(503, "FAULT_ANALYSIS_LEGACY_COPY_FAILED") from None


async def execute(rid, *, version=1, **kwargs):
    from app.fault_analysis import DEADLINE_SECONDS, advance

    try:
        if version == 2:
            from app import evidence_analysis

            from app.pi_analysis import request_scope
            from app.fault_analysis import fingerprint
            async with db_session() as session:
                result = await session.get(RunResult, rid)
                run = await session.get(Run, result.run_id)
                previous = await analysis(session, rid)
                scope = dict(profile="fault_analysis", project_id=run.project_id, result_id=rid,
                    version=2, expected_revision=previous.fault_revision if previous else 0,
                    evidence_sha256=fingerprint(kwargs.get("facts") or previous.fault_view["facts"]))
            token = request_scope.set(scope)
            try:
                return await asyncio.wait_for(
                    evidence_analysis.advance(rid, **kwargs), evidence_analysis.DEADLINE + 2
                )
            finally:
                request_scope.reset(token)
        return await asyncio.wait_for(asyncio.to_thread(advance, rid, **kwargs), DEADLINE_SECONDS)
    except TimeoutError:
        raise HTTPException(504, "FAULT_ANALYSIS_TIMEOUT") from None
    except Exception:
        raise HTTPException(503, "FAULT_ANALYSIS_GRAPH_FAILED") from None


@router.get("")
async def read(rid: int, request: Request, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    async with db_session() as s:
        await authorized(s, rid, request, "viewer", historical=True)
        return present(await analysis(s, rid))


@router.post("")
@serialized
async def start(rid: int, request: Request, body: AnalysisOptions | None = None):
    from app.fault_analysis import VERSION, snapshot

    version = VERSION
    options = {}
    if body is not None:
        from app.evidence_analysis import VERSION, freeze

        version, snapshot = VERSION, freeze
        options = body.model_dump()

    async with db_session() as s:
        result = await authorized(s, rid, request, "editor")
        existing = await analysis(s, rid)
        if existing:
            return present(existing)
        facts = snapshot(result)
    journal, view = await execute(rid, facts=facts, version=version, **options)
    async with db_session() as s:
        result = await authorized(s, rid, request, "editor")
        if snapshot(result) != facts:
            raise HTTPException(409, "FAULT_ANALYSIS_EVIDENCE_CHANGED")
        changed = await s.execute(update(RunResult).where(
            RunResult.id == rid, RunResult.fault_revision.is_(None),
        ).values(fault_revision=1, fault_version=version, fault_checkpoint=journal,
                 fault_view=view, updated_at=RunResult.updated_at))
        row = await analysis(s, rid)
        if not changed.rowcount and row is None:
            raise HTTPException(409, "FAULT_ANALYSIS_RESULT_CHANGED")
        return present(row)


@router.post("/resume")
@serialized
async def resume(rid: int, request: Request, body: Review):
    from app.fault_analysis import VERSION

    user = await auth.current_user(request)
    human = {"observation": body.observation, "user_id": user.id if user else None}

    def replay(row):
        return (
            row.fault_view["status"] == "completed"
            and row.fault_revision == body.revision + 1
            and row.fault_view.get("human") == human
        )

    async with db_session() as s:
        result = await authorized(s, rid, request, "editor")
        row = await analysis(s, rid)
        if row is None:
            raise HTTPException(404, "FAULT_ANALYSIS_NOT_FOUND")
        if replay(row):
            return present(row)
        if row.fault_version not in {VERSION, 2}:
            raise HTTPException(409, "FAULT_ANALYSIS_CHECKPOINT_VERSION_UNSUPPORTED")
        if row.fault_revision != body.revision or row.fault_view["status"] != "waiting":
            raise HTTPException(409, "FAULT_ANALYSIS_STATE_CHANGED")
        journal = row.fault_checkpoint
        history = row.fault_view.get("history")
        version = row.fault_version
        if version == 1 and body.observation in {"website", "agent", "infrastructure"}:
            raise HTTPException(422, "FAULT_ANALYSIS_OBSERVATION_VERSION_MISMATCH")
        if version == 2:
            from app.evidence_analysis import freeze

            result = await authorized(s, rid, request, "editor")
            if freeze(result) != row.fault_view["facts"]:
                raise HTTPException(409, "FAULT_ANALYSIS_EVIDENCE_CHANGED")
        await preserve_legacy(s, row, result)
    journal, view = await execute(rid, journal=journal, human=human, version=version)
    if history:
        view["history"] = history
    async with db_session() as s:
        result = await authorized(s, rid, request, "editor")
        if version == 2:
            from app.evidence_analysis import freeze

            if freeze(result) != view["facts"]:
                raise HTTPException(409, "FAULT_ANALYSIS_EVIDENCE_CHANGED")
        changed = await s.execute(
            update(RunResult)
            .where(
                RunResult.id == rid,
                RunResult.fault_revision == body.revision,
                RunResult.fault_version == version,
            )
            .values(fault_revision=body.revision + 1, fault_checkpoint=journal, fault_view=view,
                    updated_at=RunResult.updated_at)
        )
        row = await analysis(s, rid)
        if row is None or (not changed.rowcount and not replay(row)):
            raise HTTPException(409, "FAULT_ANALYSIS_STATE_CHANGED")
        return present(row)


@router.post("/deepen")
@serialized
async def deepen(rid: int, request: Request, body: DeepenOptions):
    from app.evidence_analysis import VERSION, freeze

    async with db_session() as s:
        result = await authorized(s, rid, request, "editor")
        row = await analysis(s, rid)
        if row is None:
            raise HTTPException(404, "FAULT_ANALYSIS_NOT_FOUND")
        if row.fault_revision != body.revision or row.fault_version not in {1, VERSION}:
            raise HTTPException(409, "FAULT_ANALYSIS_STATE_CHANGED")
        facts = freeze(result)
        if row.fault_version == VERSION and row.fault_view["facts"] != facts:
            raise HTTPException(409, "FAULT_ANALYSIS_EVIDENCE_CHANGED")
        history = row.fault_view.get("history", [])
        if len(history) >= 3:
            raise HTTPException(409, "FAULT_ANALYSIS_DEEPEN_LIMIT")
        previous = {key: value for key, value in row.fault_view.items() if key != "history"}
        history = [
            *history,
            {"revision": row.fault_revision, "version": row.fault_version, "analysis": previous},
        ]
        original_version = row.fault_version
        await preserve_legacy(s, row, result)
    journal, view = await execute(
        rid, version=VERSION, facts=facts, mode=body.mode, budget=body.budget
    )
    view["history"] = history
    async with db_session() as s:
        result = await authorized(s, rid, request, "editor")
        if freeze(result) != facts:
            raise HTTPException(409, "FAULT_ANALYSIS_EVIDENCE_CHANGED")
        changed = await s.execute(
            update(RunResult)
            .where(
                RunResult.id == rid,
                RunResult.fault_revision == body.revision,
                RunResult.fault_version == original_version,
            )
            .values(fault_version=VERSION, fault_revision=body.revision + 1, fault_checkpoint=journal,
                    fault_view=view, updated_at=RunResult.updated_at)
        )
        if not changed.rowcount:
            raise HTTPException(409, "FAULT_ANALYSIS_STATE_CHANGED")
        return present(await analysis(s, rid))
