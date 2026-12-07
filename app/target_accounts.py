"""Owner-only maintenance of exact encrypted account references with drift protection."""
from datetime import UTC, datetime
import json

from pydantic import Field
from sqlalchemy import select

from app import product_assets as a
from app.crypto import encrypt
from app.execution_targets import load, role_credentials
from app.models import WorkflowStage, WorkflowAction, Project


class AccountInput(a.Input):
    expected_revision: int = Field(ge=1)
    reference: str = Field(min_length=1, max_length=100)
    role: str | None = Field(default=None, min_length=1, max_length=60)
    username: str | None = Field(default=None, min_length=1, max_length=200)
    password: str | None = Field(default=None, min_length=1, max_length=200, repr=False)
    remove: bool = False
    reason: str = Field(min_length=1, max_length=2000)


def present(row, target):
    return {"target_id": row.id, "revision": row.revision,
        "roles": sorted(target["secrets"]["roles"]),
        "items": [{"reference": ref, "username": value["username"], "role": value["role"]}
            for ref, value in sorted(target["secrets"].get("accounts", {}).items())]}


async def update(session, pid, tid, body, actor):
    await a.lock_scope(session, pid)
    row, _, target = await load(session, pid, tid, check_authorization=False)
    a.require(row.revision == body.expected_revision, "TARGET_REVISION_CONFLICT")
    works = list(await session.scalars(select(WorkflowStage).where(WorkflowStage.work_project_id == pid)))
    for work in works:
        if work.work_descriptor.get("target_id") != tid:
            continue
        stage = await session.get(WorkflowStage, work.id)
        a.require(stage.state in {"completed", "failed", "cancelled"}, "TARGET_ACCOUNT_HAS_UNSETTLED_EXECUTION")
        unresolved = await session.scalar(select(WorkflowAction.id).where(WorkflowAction.stage_id == work.id,
            WorkflowAction.state.in_(["intent", "unknown"])).limit(1))
        a.require(unresolved is None, "TARGET_ACCOUNT_HAS_UNKNOWN_ACTION")
    secrets = target["secrets"]
    accounts = dict(secrets.get("accounts", {}))
    previous = accounts.get(body.reference)
    if body.remove:
        a.require(previous is not None and body.password is None and body.username is None and body.role is None,
            "ACCOUNT_REMOVAL_INVALID", 422)
        del accounts[body.reference]
    else:
        project = await session.get(Project, pid)
        a.require(body.role in project.roles and body.role in secrets["roles"] and body.username, "TARGET_ACCOUNT_ROLE_OR_USERNAME_INVALID", 422)
        password = body.password
        if password is None:
            a.require(previous is not None and previous["role"] == body.role and previous["username"] == body.username,
                "ACCOUNT_NEW_IDENTITY_REQUIRES_PASSWORD", 422)
            password = previous["password"]
        account = {"role": body.role, "username": body.username, "password": password}
        a.require(role_credentials({k: v for k, v in account.items() if k != "role"}, target["origin"]), "TARGET_ACCOUNT_SCHEMA_INVALID", 422)
        accounts[body.reference] = account
        a.require(len(accounts) <= 30, "TARGET_ACCOUNT_LIMIT_EXCEEDED", 422)
    secrets = {**secrets, "accounts": accounts}
    now = datetime.now(UTC).isoformat()
    configuration = {**row.configuration, "credential_sha256": a.digest(secrets),
        "account_history": [*row.configuration.get("account_history", []), {"reference": body.reference,
            "action": "remove" if body.remove else "upsert", "actor": actor, "reason": body.reason, "at": now}]}
    if not configuration["technical_only"]:
        configuration["sandbox_authorization"] = {**configuration["sandbox_authorization"], "expires_at": now}
    row.credentials, row.configuration, row.revision = encrypt(json.dumps(secrets)), configuration, row.revision + 1
    await session.flush()
    return present(row, {"secrets": secrets})
