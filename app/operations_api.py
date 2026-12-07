"""Authenticated operations spool; only the separate supervisor controls processes."""
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import Field

from app import auth, operations as ops
from app.config import get_settings
from app.product_assets import Input, require

router = APIRouter(prefix="/api/admin/operations", dependencies=[Depends(auth.require_admin)])


def workspace():
    value = get_settings().delivery_operations_workspace
    require(bool(value), "OPERATIONS_NOT_CONFIGURED", 404)
    return Path(value).resolve()


class JobInput(Input):
    action: Literal["backup", "restore", "prune"]
    snapshot_id: str | None = None
    target_name: str | None = None
    fingerprint: str | None = Field(default=None, pattern="^[a-f0-9]{64}$")


class PolicyInput(Input):
    expected_revision: int = Field(ge=1)
    enabled: bool
    interval_s: int = Field(ge=60, le=2592000)
    keep: int = Field(ge=1, le=3650)
    drain_s: int = Field(ge=1, le=300)


@router.get("")
async def status():
    import asyncio
    path = workspace()
    cfg = ops.configuration(path)
    heartbeat = ops.read(path / "operations/heartbeat.json") if (path / "operations/heartbeat.json").exists() else None
    jobs = sorted([ops.read(p) for p in (path / "operations/jobs").glob("*.json")], key=lambda j: j["created_at"], reverse=True)
    preview = await asyncio.to_thread(ops.retention_preview, path)
    workers = ops.read(path / "queue-processes.json") if (path / "queue-processes.json").exists() else {}
    queue_config = ops.read(path / "queue.json")
    from app.protected_purge import policy as purge_policy
    return {"policy": {k: cfg[k] for k in ("enabled", "interval_s", "keep", "drain_s", "revision")},
        "supervisor_online": bool(heartbeat and (datetime.now(UTC) - datetime.fromisoformat(heartbeat["at"])).total_seconds() < cfg["drain_s"] + 360),
        "maintenance": (path / "operations/maintenance.json").exists(), "jobs": jobs[:100],
        "workers": [{"name": name, "pid": item["pid"], "alive": ops.queue.alive(item),
            "slots": queue_config.get("worker_concurrency", 2)} for name, item in workers.items() if name != "redis"],
        "retention": preview, "permanent_delete_enabled": purge_policy(path)["enabled"],
        "permanent_delete_mode": "offline_sandbox_only", "same_disk_only": True}


@router.post("/jobs")
async def submit(body: JobInput, request: Request):
    path = workspace()
    arguments = {}
    if body.action == "restore":
        arguments = {"snapshot_id": ops.name(body.snapshot_id), "target_name": ops.name(body.target_name)}
    if body.action == "prune":
        require(body.fingerprint is not None, "RETENTION_PREVIEW_REQUIRED", 422)
        arguments = {"fingerprint": body.fingerprint}
    user = await auth.current_user(request)
    with ops.lock(path):
        return ops.request(path, body.action, actor=f"user:{user.id}" if user else "local:human", **arguments)


@router.put("/policy")
async def policy(body: PolicyInput):
    path = workspace()
    with ops.lock(path):
        cfg = ops.configuration(path)
        require(cfg["revision"] == body.expected_revision, "OPERATIONS_POLICY_CONFLICT")
        cfg.update(body.model_dump(exclude={"expected_revision"}), revision=cfg["revision"] + 1)
        ops.write(path / "operations/config.json", cfg)
    return {"revision": cfg["revision"]}
