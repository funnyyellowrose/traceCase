"""B25 policy persisted atomically with the B05 browser-pool CAS revision."""

import json
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app import auth
from app.config import get_settings
from app.models import AppSetting

KEY = "browser_capacity_v1"
MAX_CAPACITY = 10000
router = APIRouter(prefix="/api/admin/capacity", tags=["capacity"], dependencies=[Depends(auth.require_admin)])


async def policy(session):
    row = await session.get(AppSetting, KEY)
    if row is None:
        return None, None
    data = json.loads(row.value)
    if data.get("version") != 1 or type(data.get("target")) is not int or not 1 <= data["target"] <= MAX_CAPACITY:
        raise ValueError("invalid capacity policy")
    return row, data


def event(data, kind, effective):
    data["history"] = [*data.get("history", []), dict(
        kind=kind, target=data["target"], effective=effective, revision=data["revision"],
        at=datetime.now(UTC).isoformat())][-32:]


async def transition(session, pool, action, request=None):
    """Caller must commit this change only after winning the pool revision CAS."""
    row, data = await policy(session)
    if not get_settings().enable_capacity_management:
        if data is not None:
            raise ValueError("capacity_management_configuration_mismatch")
        return None
    if row is None:
        if pool.leases:
            raise ValueError("drain_browser_pool_before_enabling_capacity_management")
        data = dict(version=1, target=2, revision=0, history=[])
        pool.capacity = 2
        event(data, "initialized", 2)
        row = AppSetting(key=KEY, secret=False, value="")
        session.add(row)
    if action == "configure":
        target, revision = request
        if revision != data["revision"]:
            raise HTTPException(409, "CAPACITY_REVISION_CONFLICT")
        if type(target) is not int or not 1 <= target <= MAX_CAPACITY:
            raise HTTPException(422, "CAPACITY_VALUE_INVALID")
        data["target"] = target
        data["revision"] += 1
        event(data, "requested", pool.capacity)
    if not pool.leases and pool.capacity != data["target"]:
        pool.capacity = data["target"]
        event(data, "applied", pool.capacity)
    row.value = json.dumps(data, separators=(",", ":"))
    return dict(data, effective=pool.capacity, draining=pool.capacity != data["target"])


async def status():
    cfg = get_settings()
    if not cfg.enable_capacity_management:
        return dict(enabled=False, minimum=1, maximum=MAX_CAPACITY, target=None, effective=None,
                    draining=False, revision=None, history=[])
    result = await change("inspect")
    return dict(enabled=True, minimum=1, maximum=MAX_CAPACITY, **result["management"],
                used=result["used"], quarantined=result["quarantined"],
                model_capacity=cfg.model_quota_capacity, model_quota_enabled=cfg.enable_model_quota,
                project_capacity=cfg.scheduler_project_capacity if cfg.enable_fair_scheduler else None,
                redis_workers_supported=True)


async def change(action, value=None):
    from app.browser_quota import BrowserQuotaError, _change

    try:
        return await _change(action, value)
    except BrowserQuotaError:
        raise HTTPException(503, "CAPACITY_STORE_UNAVAILABLE_OR_CONFIGURATION_MISMATCH") from None


async def validate_startup():
    from app.db import db_session
    cfg = get_settings()
    async with db_session() as session:
        _, data = await policy(session)
    if data is not None and not cfg.enable_capacity_management:
        raise RuntimeError("B25 policy exists; keep capacity management enabled or remove it after verified drain")
    if cfg.enable_capacity_management:
        await status()


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: int = Field(ge=1, le=MAX_CAPACITY, strict=True)
    revision: int = Field(ge=0, strict=True)


@router.get("")
async def get_capacity():
    return await status()


@router.put("")
async def set_capacity(body: Request):
    if not get_settings().enable_capacity_management:
        raise HTTPException(404, "CAPACITY_MANAGEMENT_DISABLED")
    await change("configure", (body.target, body.revision))
    return await status()
