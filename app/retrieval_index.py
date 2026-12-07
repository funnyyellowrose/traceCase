"""C02 durable resumable index builds on the shared delivery service queue."""
import asyncio
from datetime import UTC, datetime, timedelta
from importlib.metadata import version as package_version
import json
import os
from pathlib import Path
import sys

import numpy as np
from pydantic import Field
from sqlalchemy import func, select

from app import product_assets as a, retrieval_sources as sources
from app.config import get_settings
from app.db import db_session
from app.models import DeliveryServiceJob as Job, RetrievalIndex as Index, RetrievalChunk as Chunk, RetrievalHead as Head, WorkflowDispatch

HANDLER = "knowledge.index.v1"
ALGORITHM = "structural-bge-bm25-rrf-v1"
BATCH = 8


class BuildInput(a.Input):
    request_key: str = Field(min_length=8, max_length=100)
    reason: str = Field(min_length=1, max_length=1000)
    expected_head_revision: int = Field(ge=0)


def model_identity():
    from app.knowledge_embeddings import asset_signature, MODEL, DIMENSION
    cfg = get_settings()
    a.require(cfg.delivery_vector_search, "RETRIEVAL_VECTOR_DISABLED", 423)
    try:
        return {"model": MODEL, "dimension": DIMENSION, "signature": asset_signature(cfg.delivery_embedding_cache),
            "runtime": {name: package_version(name) for name in ("fastembed", "onnxruntime", "tokenizers", "numpy")}}
    except Exception:
        raise a.DeliveryError("RETRIEVAL_MODEL_NOT_INSTALLED", 503) from None


async def plan(session, pid, vid, *, historical=False):
    from app.retrieval_embedding import tokenizer, segments
    value, _, _ = (await sources.selected(session, pid, [vid], historical=historical))[0]
    encoder = tokenizer(get_settings().delivery_embedding_cache)
    parts = []
    for source in await sources.chunks(session, value, pid):
        searchable = source["text"] + "\n" + " / ".join(source["headings"]) + "\n" + json.dumps(source["metadata"], ensure_ascii=False, sort_keys=True)
        for text in segments(searchable, encoder):
            parts.append({"ordinal": len(parts), "source": source, "embedding_text": text})
            a.require(len(parts) <= get_settings().delivery_retrieval_max_chunks, "RETRIEVAL_CHUNK_LIMIT", 413)
    return value, parts


def vector(value):
    from app.knowledge_embeddings import DIMENSION
    array = np.asarray(value, dtype=np.float32)
    a.require(array.shape == (DIMENSION,) and bool(np.isfinite(array).all()) and abs(float(np.linalg.norm(array)) - 1) < .005,
              "RETRIEVAL_VECTOR_INVALID")
    return array.tolist()


async def embed_process(texts, identity, *, query=False):
    environment = {key: val for key, val in os.environ.items() if key in {"PATH", "LANG", "LC_ALL"}}
    environment.update(OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", TOKENIZERS_PARALLELISM="false", PYTHONIOENCODING="utf-8")
    process = await asyncio.create_subprocess_exec(sys.executable, str(Path(__file__).with_name("retrieval_embedding.py")),
        str(Path(get_settings().delivery_embedding_cache).resolve()), stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=environment, close_fds=True)
    try:
        async with asyncio.timeout(get_settings().delivery_embedding_timeout_s):
            output, _ = await process.communicate(json.dumps({"texts": texts, "query": query, "signature": identity["signature"]}, ensure_ascii=False).encode())
        a.require(process.returncode == 0 and len(output) <= 2 * 1024**2, "RETRIEVAL_EMBEDDING_UNAVAILABLE", 503)
        response = json.loads(output)
        a.require(response.get("ok") is True, response.get("code", "RETRIEVAL_EMBEDDING_UNAVAILABLE"), 503)
        a.require(response.get("signature") == identity["signature"] and len(response["vectors"]) == len(texts), "RETRIEVAL_MODEL_CHANGED")
        return [vector(item) for item in response["vectors"]]
    except TimeoutError:
        raise a.DeliveryError("RETRIEVAL_EMBEDDING_TIMEOUT", 503) from None
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def enqueue(session, index, request_key, actor, request_data):
    from app import workflow_queue as queue, delivery_services as services
    a.require(get_settings().enable_delivery_queue, "DELIVERY_QUEUE_DISABLED", 423)
    gate = await queue.gate(session)
    fingerprint = a.digest({"pid": index.project_id, "vid": index.version_id, "request": request_data, "actor": actor})
    previous = await session.scalar(select(Job).where(Job.request_key == request_key))
    if previous:
        a.require(previous.request_sha256 == fingerprint, "IDEMPOTENCY_KEY_REUSED")
        return previous
    count = await session.scalar(select(func.count()).select_from(WorkflowDispatch).where(WorkflowDispatch.state.in_(queue.ACTIVE)))
    a.require(count < gate.configuration["backlog_limit"], "DELIVERY_BACKLOG_FULL", 429)
    contract = {"handler": HANDLER, "index_id": index.id, "project_id": index.project_id,
        "version_id": index.version_id, "specification_sha256": index.specification_sha256,
        "deadline": (datetime.now(UTC) + timedelta(seconds=get_settings().delivery_index_timeout_s)).isoformat()}
    job = Job(id=a.identity(), project_id=index.project_id, version_id=index.version_id, handler=HANDLER,
        contract=contract, contract_sha256=a.digest(contract), state="queued", revision=1, attempt=0,
        history=[], request_key=request_key, request_sha256=fingerprint,
        result={"index_id": index.id, "completed_chunks": await session.scalar(select(func.count()).select_from(Chunk).where(Chunk.index_id == index.id)), "total_chunks": index.total_chunks})
    services.audit(job, "created", actor=actor, reason=request_data["reason"])
    session.add(job)
    await session.flush()
    session.add(WorkflowDispatch(id=a.identity(), service_id=job.id, generation=1, epoch=gate.epoch,
        queue="generation", handler=HANDLER, payload={}, state="pending"))
    await session.flush()
    return job


async def create(session, pid, vid, body, actor):
    from app import workflow_queue as queue
    await queue.gate(session)
    await a.lock_scope(session, pid)
    existing = await session.scalar(select(Job).where(Job.request_key == body.request_key))
    if existing:
        a.require(existing.project_id == pid and existing.version_id == vid and existing.handler == HANDLER, "IDEMPOTENCY_KEY_REUSED")
        return await enqueue(session, await session.get(Index, existing.contract["index_id"]), body.request_key, actor, body.model_dump())
    identity = model_identity()
    value, parts = await plan(session, pid, vid)
    head = await session.get(Head, vid)
    a.require((head.revision if head else 0) == body.expected_head_revision, "RETRIEVAL_HEAD_CONFLICT")
    active_job = await session.scalar(select(Job).where(Job.version_id == vid, Job.state.in_(("queued", "running", "needs_verification"))))
    a.require(active_job is None, "RETRIEVAL_BUILD_ALREADY_ACTIVE")
    spec = {"algorithm": ALGORITHM, "model": identity, "version_sha256": value.sha256,
        "parse_id": value.content.get("parse_id"), "parse_sha256": value.content.get("parse_sha256"),
        "plan_sha256": a.digest(parts), "head_revision": body.expected_head_revision}
    index = Index(id=a.identity(), project_id=pid, version_id=vid, specification=spec,
        specification_sha256=a.digest(spec), total_chunks=len(parts), state="building")
    session.add(index)
    await session.flush()
    return await enqueue(session, index, body.request_key, actor, body.model_dump())


async def validate_job(session, job):
    a.require(job.handler == job.contract["handler"] == HANDLER and a.digest(job.contract) == job.contract_sha256, "SERVICE_CONTRACT_CHANGED")
    a.require(datetime.fromisoformat(job.contract["deadline"]) > datetime.now(UTC), "SERVICE_DEADLINE_EXCEEDED")
    index = await session.get(Index, job.contract["index_id"])
    a.require(index is not None and index.project_id == job.project_id == job.contract["project_id"]
        and index.version_id == job.version_id == job.contract["version_id"], "SERVICE_INPUT_OUTSIDE_PROJECT", 403)
    a.require(index.specification_sha256 == job.contract["specification_sha256"] == a.digest(index.specification), "RETRIEVAL_INDEX_CHANGED")
    value, _, _ = (await sources.selected(session, job.project_id, [job.version_id]))[0]
    a.require(value.sha256 == index.specification["version_sha256"], "RETRIEVAL_SOURCE_CHANGED")
    a.require(index.specification["algorithm"] == ALGORITHM and model_identity() == index.specification["model"], "RETRIEVAL_MODEL_CHANGED")
    return index


def manifest(rows):
    return a.digest([{ "ordinal": r.ordinal, "sha256": r.sha256, "embedding_sha256": r.embedding_sha256} for r in rows])


def validate_rows(index, rows, planned=None):
    for ordinal, row in enumerate(rows):
        a.require(row.ordinal == ordinal and a.digest(row.payload) == row.sha256
            and a.digest(row.embedding) == row.embedding_sha256, "RETRIEVAL_INDEX_CHANGED")
        vector(row.embedding)
        if planned is not None:
            a.require(row.payload == planned[ordinal], "RETRIEVAL_INDEX_CHANGED")
    if index.state == "ready":
        a.require(len(rows) == index.total_chunks and index.manifest_sha256 == manifest(rows), "RETRIEVAL_INDEX_CHANGED")


async def finish(session, ticket, job, owner, *, error=None):
    from app import workflows as w, delivery_services as services
    w.owned(job, owner)
    if ticket.state == "cancelling":
        state, reason = "cancelled", "USER_CANCELLED"
    elif error:
        state, reason = "failed", error
    else:
        index = await validate_job(session, job)
        _, planned = await plan(session, job.project_id, job.version_id)
        a.require(a.digest(planned) == index.specification["plan_sha256"], "RETRIEVAL_SOURCE_CHANGED")
        rows = list(await session.scalars(select(Chunk).where(Chunk.index_id == index.id).order_by(Chunk.ordinal)))
        validate_rows(index, rows, planned)
        a.require(len(rows) == index.total_chunks, "RETRIEVAL_INDEX_INCOMPLETE")
        head = await session.get(Head, job.version_id)
        a.require((head.revision if head else 0) == index.specification["head_revision"], "RETRIEVAL_HEAD_CONFLICT")
        index.state, index.manifest_sha256 = "ready", manifest(rows)
        if head:
            head.index_id, head.revision = index.id, head.revision + 1
        else:
            session.add(Head(version_id=job.version_id, index_id=index.id, revision=1))
        state, reason = "completed", None
        job.result = {**job.result, "completed_chunks": len(rows), "manifest_sha256": index.manifest_sha256}
    job.state = ticket.state = state
    job.reason = ticket.error = reason
    job.owner = job.lease_expires_at = None
    job.revision += 1
    services.audit(job, state, reason=reason, result=job.result)


async def run(ticket_id, jid, pid, owner):
    from app import workflow_queue as queue, workflows as w, delivery_services as services
    async def build():
        async with db_session(fenced=False) as session:
            job = await session.get(Job, jid)
            w.owned(job, owner)
            index = await validate_job(session, job)
            _, planned = await plan(session, pid, job.version_id)
            a.require(a.digest(planned) == index.specification["plan_sha256"], "RETRIEVAL_SOURCE_CHANGED")
            existing = list(await session.scalars(select(Chunk).where(Chunk.index_id == index.id).order_by(Chunk.ordinal)))
            validate_rows(index, existing, planned)
            identity, index_id = index.specification["model"], index.id
        for start in range(len(existing), len(planned), BATCH):
            batch = planned[start:start + BATCH]
            vectors = await embed_process([item["embedding_text"] for item in batch], identity)
            async with db_session(fenced=False) as session:
                await queue.gate(session)
                job = await session.get(Job, jid)
                w.owned(job, owner)
                ticket = await session.get(WorkflowDispatch, ticket_id)
                a.require(ticket.state == "running", "RETRIEVAL_BUILD_CANCELLED")
                await validate_job(session, job)
                for item, embedding in zip(batch, vectors, strict=True):
                    session.add(Chunk(id=a.identity(), index_id=index_id, ordinal=item["ordinal"], payload=item,
                        sha256=a.digest(item), embedding=embedding, embedding_sha256=a.digest(embedding)))
                job.result = {**job.result, "completed_chunks": start + len(batch)}
    work = asyncio.create_task(build())
    error = None
    try:
        while not work.done():
            done, _ = await asyncio.wait({work}, timeout=1)
            if done:
                break
            async with db_session(fenced=False) as session:
                await queue.gate(session)
                ticket = await session.get(WorkflowDispatch, ticket_id)
                job = await session.get(Job, jid)
                if ticket.state == "cancelling":
                    work.cancel()
                    await asyncio.gather(work, return_exceptions=True)
                    await finish(session, ticket, job, owner)
                    return "cancelled"
                await services.heartbeat(session, jid, owner)
        try:
            await work
        except a.DeliveryError as exc:
            error = str(exc)
        except Exception:
            error = "RETRIEVAL_BUILD_FAILED"
        async with db_session(fenced=False) as session:
            await queue.gate(session)
            job = await session.get(Job, jid)
            ticket = await session.get(WorkflowDispatch, ticket_id)
            await finish(session, ticket, job, owner, error=error)
            return job.state
    finally:
        if not work.done():
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)


async def retry(session, pid, jid, body, actor):
    from app import workflow_queue as queue, delivery_services as services
    await queue.gate(session)
    await a.lock_scope(session, pid)
    old = await session.get(Job, jid)
    a.require(old is not None and old.project_id == pid and old.handler == HANDLER, "SERVICE_NOT_IN_PROJECT", 404)
    previous = await session.scalar(select(Job).where(Job.request_key == body.request_key))
    index = await session.get(Index, old.contract["index_id"])
    if previous:
        return await enqueue(session, index, body.request_key, actor, body.model_dump())
    a.require(old.id == body.expected_job_id and old.revision == body.expected_revision
        and old.state in {"failed", "blocked", "cancelled", "needs_verification"}, "SERVICE_REVISION_OR_STATE_CONFLICT")
    latest = await session.scalar(select(Job).where(Job.version_id == old.version_id).order_by(Job.created_at.desc(), Job.id.desc()).limit(1))
    a.require(latest.id == old.id and index.state == "building", "SERVICE_REVISION_OR_STATE_CONFLICT")
    a.require(index.specification["model"] == model_identity(), "RETRIEVAL_MODEL_CHANGED_REBUILD_REQUIRED")
    if old.state == "needs_verification":
        old.state, old.reason, old.revision = "cancelled", "EXPLICIT_PURE_INDEX_RETRY", old.revision + 1
        services.audit(old, "explicit_retry", actor=actor, reason=body.reason)
        for ticket in await session.scalars(select(WorkflowDispatch).where(WorkflowDispatch.service_id == old.id, WorkflowDispatch.state.in_(queue.ACTIVE))):
            ticket.state = "superseded"
    return await enqueue(session, index, body.request_key, actor, body.model_dump())


async def status(session, pid, vid):
    await a.version(session, pid, vid)
    head = await session.get(Head, vid)
    indexes = list(await session.scalars(select(Index).where(Index.version_id == vid).order_by(Index.created_at.desc())))
    jobs = list(await session.scalars(select(Job).where(Job.version_id == vid).order_by(Job.created_at.desc(), Job.id.desc())))
    return {"version_id": vid, "head_revision": head.revision if head else 0, "active_index_id": head.index_id if head else None,
        "indexes": [{"id": i.id, "state": i.state, "specification": i.specification, "manifest_sha256": i.manifest_sha256,
            "total_chunks": i.total_chunks} for i in indexes],
        "jobs": [{"id": j.id, "state": j.state, "revision": j.revision, "reason": j.reason, "result": j.result,
            "attempt": j.attempt, "history": j.history} for j in jobs]}
