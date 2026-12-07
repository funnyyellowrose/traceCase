"""Attempt persistence and credential-free execution snapshots (B04)."""

from __future__ import annotations

import hashlib
import json
import os
import socket
from datetime import UTC, datetime
from urllib.parse import urlsplit, urlunsplit

from app.config import get_settings
from app.db import db_session
from app.models import RunAttempt
from app.redaction import redact

RESULT_FIELDS = ("video_url", "trace_url", "steps", "diagnostics", "diagnosis",
                 "judge_reason", "final_answer", "error", "latency_ms", "verdict", "terminal_evidence", "execution_modes")


async def interrupt_attempts(session, result_ids, reason):
    from sqlalchemy import update

    await session.execute(update(RunAttempt).where(
        RunAttempt.result_id.in_(result_ids), RunAttempt.status == "running"
    ).values(status="interrupted", error=reason, finished_at=datetime.now(UTC)))


def safe_url(value: str | None) -> str | None:
    if not value:
        return value
    try:
        parts = urlsplit(value)
        host = parts.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        if parts.port:
            host += f":{parts.port}"
        return urlunsplit((parts.scheme, host, parts.path, "", ""))
    except ValueError:
        return "[invalid URL]"


def make_snapshot(spec, config, case_data, *, project_id, environment_id, credential_id):
    from app.evidence_policy import modes
    s = get_settings()
    from app.model_quota import capacity_for

    data = {
        "schema_version": "1.0",
        "project_id": project_id, "environment_id": environment_id,
        "case": case_data,
        "memory": getattr(spec, "memory_context", None),
        "execution": {"prompt": spec.prompt, "expected": spec.expected,
                      "assertions": spec.assertions,
                      "start_url": safe_url(spec.start_url), "timeout_s": spec.timeout_s,
                      "max_steps": spec.max_steps, "report_language": s.report_language,
                      "case_retries": s.case_retries},
        "model": {"base_url": safe_url(config.base_url), "judge_model": config.model,
                  "agent_model": config.agent_model or config.model,
                  "verify_ssl": s.gateway_verify_ssl, "max_tokens": s.gateway_max_tokens},
        "request_policy": {"enabled": s.enable_llm_budget, "request_timeout_s": s.llm_request_timeout_s,
                           "max_attempts": s.llm_max_attempts, "backoff_s": s.llm_retry_backoff_s,
                           "max_backoff_s": s.llm_retry_max_backoff_s},
        "browser_quota": {"enabled": s.enable_browser_quota, "capacity": s.max_global_concurrency},
        "model_quota": {"enabled": s.enable_model_quota,
                        "capacity": capacity_for(config.base_url) if s.enable_model_quota else s.model_quota_capacity,
                        "wait_s": s.model_quota_wait_s, "ttl_s": s.model_quota_ttl_s,
                        "heartbeat_s": s.model_quota_heartbeat_s},
        "account_lease": {"enabled": s.enable_account_leases, "ttl_s": s.account_lease_ttl_s,
                          "heartbeat_s": s.account_heartbeat_s, "wait_s": s.account_wait_s},
        "authentication": {"credential_id": credential_id,
                           "mode": "session" if spec.login_state else "password" if spec.login_username else "none"},
        "network_policy": {"mode": s.browser_network_mode, "policy": getattr(spec, "network_policy", None)},
    }
    sanitized = redact(data, (config.api_key, spec.login_password, spec.login_state))
    sanitized["execution_modes"] = modes(spec)
    return sanitized


def snapshot_hash(snapshot):
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


async def start_attempt(result_id, number, trigger, snapshot):
    async with db_session() as session:
        row = RunAttempt(result_id=result_id, number=number, trigger=trigger,
                         worker_id=f"{socket.gethostname()}:{os.getpid()}", status="running",
                         snapshot=snapshot, snapshot_hash=snapshot_hash(snapshot), diagnostics=[],
                         execution_modes=snapshot.get("execution_modes"))
        session.add(row)
        await session.flush()
        return row.id


async def finish_attempt(attempt_id, result=None, *, interrupted=False):
    from sqlalchemy import update

    async with db_session() as session:
        row = await session.get(RunAttempt, attempt_id)
        if row is None or row.status != "running":
            return
        values = {field: getattr(result, field, None) for field in RESULT_FIELDS} if result is not None else {}
        if result is not None and not values.get("diagnostics"):
            values["diagnostics"] = row.diagnostics
        if result is not None and not values.get("execution_modes"):
            values["execution_modes"] = row.execution_modes
        values["status"] = "interrupted" if interrupted else "cancelled" if result.error == "cancelled" else result.status
        if interrupted:
            values["error"] = "execution_interrupted"
            values["latency_ms"] = max(0, int((datetime.now(UTC) - row.started_at.replace(tzinfo=UTC)).total_seconds() * 1000))
        values["finished_at"] = datetime.now(UTC)
        await session.execute(update(RunAttempt).where(
            RunAttempt.id == attempt_id, RunAttempt.status == "running").values(**values))


def serialize_attempt(row):
    from app.artifacts import present
    from app.evidence_policy import present as present_modes

    def iso(value):
        return (value if value.tzinfo else value.replace(tzinfo=UTC)).isoformat() if value else None

    return {"id": row.id, "result_id": row.result_id, "number": row.number,
            "trigger": row.trigger, "status": row.status, "worker_id": row.worker_id,
            "snapshot": row.snapshot, "snapshot_hash": row.snapshot_hash,
            "started_at": iso(row.started_at), "finished_at": iso(row.finished_at),
            **{field: (None if field == "diagnosis" and not get_settings().enable_diagnostics
                       else getattr(row, field)) for field in RESULT_FIELDS},
            "execution_modes": present_modes(row.execution_modes), **present(row)}
