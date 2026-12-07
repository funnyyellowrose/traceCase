"""Independent report review endpoints with durable cancellation and fenced results."""

import asyncio
from contextlib import suppress
from datetime import UTC, datetime, timedelta
import json
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import update

from app import auth, parallel_review as review
from app.config import get_settings
from app.db import db_session
from app.models import Run, RunResult

router = APIRouter(
    prefix="/api/results/{rid}/parallel-review", dependencies=[Depends(auth.require_user)]
)


async def authorized(s, rid, request, role):
    from app.api import _project_access

    if not get_settings().enable_parallel_review:
        raise HTTPException(404, "PARALLEL_REVIEW_DISABLED")
    result = await s.get(RunResult, rid)
    run = await s.get(Run, result.run_id) if result else None
    if run is None:
        raise HTTPException(404, "RESULT_NOT_FOUND")
    await _project_access(request, run.project_id, role)
    if result.status not in {"failed", "error"} or run.status not in {
        "completed",
        "failed",
        "cancelled",
    }:
        raise HTTPException(409, "PARALLEL_REVIEW_REQUIRES_TERMINAL_FAILURE")
    return result


def present(row):
    if row is None or row.review_identity is None:
        return None
    expiry = row.review_expires_at
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=UTC)
    status = (
        "interrupted" if row.review_status == "running" and expiry <= datetime.now(UTC) else row.review_status
    )
    return {**row.review_view, "status": status}


async def finish(rid, identity, status, view):
    async with db_session() as s:
        await s.execute(
            update(RunResult)
            .where(
                RunResult.id == rid,
                RunResult.review_identity == identity,
                RunResult.review_status == "running",
                RunResult.review_expires_at > datetime.now(UTC),
            )
            .values(review_status=status, review_view=view, updated_at=RunResult.updated_at)
        )
        return present(await s.get(RunResult, rid, populate_existing=True))


@router.get("")
async def read(rid: int, request: Request):
    async with db_session() as s:
        await authorized(s, rid, request, "viewer")
        return present(await s.get(RunResult, rid, populate_existing=True))


@router.post("/cancel")
async def cancel(rid: int, request: Request):
    async with db_session() as s:
        await authorized(s, rid, request, "editor")
        await s.execute(
            update(RunResult)
            .where(
                RunResult.id == rid,
                RunResult.review_status == "running",
                RunResult.review_expires_at > datetime.now(UTC),
            )
            .values(review_status="cancelled", updated_at=RunResult.updated_at)
        )
        return present(await s.get(RunResult, rid, populate_existing=True))


@router.post("")
async def start(rid: int, request: Request):
    from app.llm import llm_config

    identity = uuid4().hex
    async with db_session() as s:
        result = await authorized(s, rid, request, "editor")
        if result.review_identity is not None:
            return present(result)
        frozen = review.freeze(result)
        view = {"snapshot_hash": review.snapshot_hash(frozen), "facts": json.loads(frozen)}
        inserted = await s.execute(update(RunResult).where(
            RunResult.id == rid, RunResult.review_identity.is_(None),
        ).values(
            review_identity=identity, review_status="running",
            review_expires_at=datetime.now(UTC) + timedelta(seconds=review.TOTAL_TIMEOUT + 5),
            review_view=view, updated_at=RunResult.updated_at,
        ))
        if not inserted.rowcount:
            return present(await s.get(RunResult, rid, populate_existing=True))

    async def evaluate():
        async with asyncio.timeout(2):
            await review.SLOTS.acquire()
        try:
            return await review.compare(frozen, await llm_config())
        finally:
            review.SLOTS.release()

    task = asyncio.create_task(evaluate())
    try:
        async with asyncio.timeout(review.TOTAL_TIMEOUT):
            while not task.done():
                if await request.is_disconnected():
                    return await finish(rid, identity, "cancelled", view)
                async with db_session() as s:
                    row = await s.get(RunResult, rid, populate_existing=True)
                    if row is None or row.review_identity != identity or row.review_status != "running":
                        return present(row)
                await asyncio.wait({task}, timeout=0.25)
            outcome = task.result()
            status = (
                "completed"
                if any(r["status"] == "completed" for r in outcome["roles"])
                else "failed"
            )
            return await finish(rid, identity, status, {**view, **outcome})
    except TimeoutError:
        return await finish(rid, identity, "timeout", view)
    except asyncio.CancelledError:
        await finish(rid, identity, "cancelled", view)
        raise
    except Exception:
        return await finish(rid, identity, "failed", view)
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await task
