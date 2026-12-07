"""Bounded deterministic service jobs on the same outbox and admission gate as agents."""
import asyncio
from datetime import UTC, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import socket
import sys

from sqlalchemy import select, update

from app.config import get_settings
from app.db import db_session
from app.models import DeliveryServiceJob as Job, MaterialUpload, MaterialParse, WorkflowDispatch
from app.product_assets import digest, identity, require, DeliveryError
from app import workflows as w

HANDLER = "source.parse.v1"
HANDLERS = {HANDLER, "knowledge.index.v1", "preparation.v1"}


def parser_identity():
    from app.material_parser import VERSION
    path = Path(__file__).with_name("material_parser.py")
    return {"version": VERSION, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def audit(job, action, **fields):
    job.history = [*(job.history or []), {"action": action, "at": datetime.now(UTC).isoformat(), **fields}]


async def create(session, upload, request_key, actor, *, request_data=None):
    from app import workflow_queue as queue
    require(get_settings().enable_delivery_queue, "DELIVERY_QUEUE_DISABLED", 423)
    current = await queue.gate(session)
    fingerprint = digest({"upload": upload.id, "request_key": request_key, "actor": actor, "request": request_data})
    previous = await session.scalar(select(Job).where(Job.request_key == request_key))
    if previous:
        require(previous.request_sha256 == fingerprint, "IDEMPOTENCY_KEY_REUSED")
        return previous
    from sqlalchemy import func
    count = await session.scalar(select(func.count()).select_from(WorkflowDispatch).where(WorkflowDispatch.state.in_(queue.ACTIVE)))
    require(count < current.configuration["backlog_limit"], "DELIVERY_BACKLOG_FULL", 429)
    descriptor = {"handler": HANDLER, "upload_id": upload.id, "project_id": upload.project_id,
        "source_sha256": upload.source_sha256, "parser": parser_identity(),
        "deadline": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        "timeout_s": get_settings().delivery_material_timeout_s}
    job = Job(id=identity(), project_id=upload.project_id, upload_id=upload.id, handler=HANDLER,
        contract=descriptor, contract_sha256=digest(descriptor), state="queued", revision=1, attempt=0,
        history=[], request_key=request_key, request_sha256=fingerprint)
    audit(job, "created", actor=actor)
    session.add(job)
    await session.flush()
    session.add(WorkflowDispatch(id=identity(), service_id=job.id, generation=1, epoch=current.epoch,
        queue="generation", handler=HANDLER, payload={}, state="pending"))
    await session.flush()
    return job


async def validate(session, job):
    if job.handler == "preparation.v1":
        from app.execution_preparation import validate_job
        return await validate_job(session, job)
    if job.handler == "knowledge.index.v1":
        from app.retrieval_index import validate_job
        return await validate_job(session, job)
    require(digest(job.contract) == job.contract_sha256, "SERVICE_CONTRACT_CHANGED")
    require(job.handler == HANDLER == job.contract["handler"], "SERVICE_HANDLER_NOT_INSTALLED")
    require(job.contract["parser"] == parser_identity(), "SOURCE_PARSER_CHANGED_RETRY_REQUIRED")
    require(datetime.fromisoformat(job.contract["deadline"]) > datetime.now(UTC), "SERVICE_DEADLINE_EXCEEDED")
    upload = await session.get(MaterialUpload, job.upload_id)
    require(upload is not None and upload.project_id == job.project_id == job.contract["project_id"]
            and upload.id == job.contract["upload_id"], "SERVICE_INPUT_OUTSIDE_PROJECT", 403)
    require(upload.source_sha256 == job.contract["source_sha256"] == hashlib.sha256(upload.source).hexdigest(),
            "SERVICE_SOURCE_HASH_CHANGED")
    from app.lifecycle import active
    await active(session, job.project_id, "upload", upload.id)
    return upload


async def claim(session, job):
    await validate(session, job)
    require(job.state == "queued", "SERVICE_NOT_QUEUED")
    owner = identity()
    changed = await session.execute(update(Job).where(Job.id == job.id, Job.revision == job.revision,
        Job.state == "queued").values(state="running", revision=job.revision + 1, attempt=job.attempt + 1,
            owner=owner, lease_expires_at=datetime.now(UTC) + timedelta(seconds=get_settings().delivery_lease_s))
            .execution_options(synchronize_session=False))
    require(changed.rowcount == 1, "SERVICE_ALREADY_OWNED")
    await session.refresh(job)
    audit(job, "claimed", pid=os.getpid(), worker=socket.gethostname(), attempt=job.attempt)
    return owner


async def heartbeat(session, jid, owner):
    job = await session.get(Job, jid)
    w.owned(job, owner)
    await validate(session, job)
    changed = await session.execute(update(Job).where(Job.id == jid, Job.owner == owner,
        Job.state == "running", Job.lease_expires_at > datetime.now(UTC)).values(
            lease_expires_at=datetime.now(UTC) + timedelta(seconds=get_settings().delivery_lease_s))
            .execution_options(synchronize_session=False))
    require(changed.rowcount == 1, "SERVICE_OWNERSHIP_LOST")


async def parse_process(filename, data, timeout):
    environment = {key: value for key, value in os.environ.items() if key in {"PATH", "LANG", "LC_ALL"}}
    environment.update(OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", PYTHONIOENCODING="utf-8")
    process = await asyncio.create_subprocess_exec(sys.executable, str(Path(__file__).with_name("material_parser.py")),
        filename, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        env=environment, close_fds=True)
    try:
        async with asyncio.timeout(timeout):
            stdout, _ = await process.communicate(data)
        require(process.returncode == 0 and len(stdout) <= 2 * 1024 * 1024, "MATERIAL_PARSER_PROCESS_FAILED")
        result = json.loads(stdout)
        require(result.get("ok") is True, result.get("code", "MATERIAL_PARSE_FAILED"))
        return result["result"]
    except TimeoutError:
        raise DeliveryError("MATERIAL_PARSE_TIMEOUT") from None
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


def validate_output(result, source_sha256):
    from app.material_parser import MAX_TEXT, MAX_CHUNKS, VERSION
    require(isinstance(result, dict) and result.get("source_sha256") == source_sha256
            and result.get("parser_version") == VERSION, "MATERIAL_PARSE_RESULT_INVALID")
    require(isinstance(result.get("text"), str) and 0 < len(result["text"]) <= MAX_TEXT,
            "MATERIAL_PARSE_RESULT_INVALID")
    chunks = result.get("chunks")
    require(isinstance(chunks, list) and 0 < len(chunks) <= MAX_CHUNKS, "MATERIAL_PARSE_RESULT_INVALID")
    cursor = 0
    for ordinal, chunk in enumerate(chunks):
        require(isinstance(chunk, dict) and chunk.get("ordinal") == ordinal and isinstance(chunk.get("location"), dict)
                and type(chunk.get("start")) is int and type(chunk.get("end")) is int
                and cursor <= chunk["start"] < chunk["end"] <= len(result["text"]), "MATERIAL_PARSE_RESULT_INVALID")
        require(not result["text"][cursor:chunk["start"]].strip()
                and result["text"][chunk["start"]:chunk["end"]] == chunk.get("text")
                and hashlib.sha256(chunk["text"].encode()).hexdigest() == chunk.get("sha256"), "MATERIAL_PARSE_RESULT_INVALID")
        cursor = chunk["end"]
    require(not result["text"][cursor:].strip() and isinstance(result.get("warnings"), list)
            and all(isinstance(item, dict) and isinstance(item.get("code"), str)
                    and isinstance(item.get("blocking"), bool) for item in result["warnings"])
            and type(result.get("complete")) is bool
            and result["complete"] == (not any(item["blocking"] for item in result["warnings"])),
            "MATERIAL_PARSE_RESULT_INVALID")


async def finish(session, ticket, job, owner, result=None, *, error=None):
    w.owned(job, owner)
    if ticket.state == "cancelling":
        job.state = ticket.state = "cancelled"
        job.reason = "USER_CANCELLED"
    else:
        await validate(session, job)
        if error:
            job.state = ticket.state = "failed"
            job.reason = ticket.error = error
        else:
            validate_output(result, job.contract["source_sha256"])
            row = MaterialParse(id=identity(), upload_id=job.upload_id, job_id=job.id,
                parser_version=job.contract["parser"]["version"], parser_sha256=job.contract["parser"]["sha256"],
                source_sha256=job.contract["source_sha256"], payload=result, sha256=digest(result))
            session.add(row)
            await session.flush()
            job.state = ticket.state = "completed"
            job.result = {"parse_id": row.id, "parse_sha256": row.sha256, "complete": result["complete"]}
    job.revision += 1
    job.owner = job.lease_expires_at = None
    audit(job, job.state, reason=job.reason, result=job.result)


async def run(ticket_id, jid, pid, owner):
    from app import workflow_queue as queue
    async with db_session(fenced=False) as session:
        job = await session.get(Job, jid)
        handler = job.handler
    if handler == "knowledge.index.v1":
        from app.retrieval_index import run as run_index
        return await run_index(ticket_id, jid, pid, owner)
    if handler == "preparation.v1":
        from app.execution_preparation import run as prepare
        return await prepare(ticket_id, jid, pid, owner)
    async with db_session(fenced=False) as session:
        job = await session.get(Job, jid)
        w.owned(job, owner)
        upload = await validate(session, job)
        filename, source = upload.filename, upload.source
        timeout = min(job.contract["timeout_s"], (datetime.fromisoformat(job.contract["deadline"]) - datetime.now(UTC)).total_seconds())
    work = asyncio.create_task(parse_process(filename, source, timeout))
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
                await heartbeat(session, jid, owner)
        result, error = None, None
        try:
            result = await work
        except DeliveryError as exc:
            error = str(exc)
        except Exception:
            error = "MATERIAL_PARSE_FAILED"
        async with db_session(fenced=False) as session:
            await queue.gate(session)
            ticket = await session.get(WorkflowDispatch, ticket_id)
            job = await session.get(Job, jid)
            await finish(session, ticket, job, owner, result, error=error)
            return job.state
    finally:
        if not work.done():
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)


async def recover_expired(session):
    for job in await session.scalars(select(Job).where(Job.state == "running", Job.lease_expires_at <= datetime.now(UTC))):
        job.state, job.reason = "needs_verification", "SERVICE_OWNER_LOST_EXPLICIT_RETRY_REQUIRED"
        job.owner = job.lease_expires_at = None
        job.revision += 1
        audit(job, "needs_verification", reason=job.reason)
