"""Project-scoped trusted adapter installation and encrypted target configuration."""
import hashlib
import inspect
import json
import ipaddress
from datetime import UTC, datetime
from pathlib import Path

from pydantic import Field
from sqlalchemy import select

from app import product_assets as a
from app.crypto import encrypt, decrypt
from app.models import ExecutionTarget, Environment, Project
from app.site_adapters import installed


class TargetInput(a.Input):
    environment_id: int
    adapter: str = Field(min_length=1, max_length=100)
    build_id: str = Field(min_length=1, max_length=200)
    data_generation: int = Field(ge=1)
    credentials: dict
    technical_only: bool = True


class SandboxAuthorization(a.Input):
    expected_revision: int = Field(ge=1)
    case_version_ids: list[str] = Field(min_length=1, max_length=500)
    roles: list[str] = Field(min_length=1, max_length=30)
    expires_at: datetime
    synthetic_data: bool
    isolated_environment: bool
    decision_reference: str = Field(min_length=8, max_length=2000)


class RevokeAuthorization(a.Input):
    expected_revision: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=2000)


async def revoke(session, pid, tid, body, actor):
    await a.lock_scope(session, pid)
    row = await session.get(ExecutionTarget, tid)
    a.require(row is not None and row.project_id == pid, "TARGET_NOT_AVAILABLE", 403)
    a.require(row.revision == body.expected_revision, "TARGET_REVISION_CONFLICT")
    row.enabled, row.revision = False, row.revision + 1
    row.configuration = {**row.configuration, "authorization_history": [*row.configuration.get("authorization_history", []),
        {"action": "revoke", "actor": actor, "reason": body.reason, "at": datetime.now(UTC).isoformat()}]}
    await session.flush()
    await refresh(session, row.environment_id)
    return row


async def authorize(session, pid, tid, body, actor):
    from urllib.parse import urlsplit
    await a.lock_scope(session, pid)
    row, _, target = await load(session, pid, tid, check_authorization=False)
    a.require(row.revision == body.expected_revision, "TARGET_REVISION_CONFLICT")
    a.require(body.synthetic_data and body.isolated_environment, "SANDBOX_ATTESTATION_REQUIRED", 422)
    try:
        loopback = ipaddress.ip_address(urlsplit(target["origin"]).hostname).is_loopback
    except ValueError:
        loopback = False
    a.require(loopback, "SANDBOX_LOOPBACK_ORIGIN_REQUIRED", 422)
    a.require(body.expires_at.tzinfo is not None and body.expires_at > datetime.now(UTC), "SANDBOX_AUTHORIZATION_EXPIRED", 422)
    a.require(set(body.roles) <= set(target["secrets"]["roles"]), "SANDBOX_ROLE_OUTSIDE_TARGET", 403)
    a.require(len(set(body.case_version_ids)) == len(body.case_version_ids), "DUPLICATE_VERSION_REFERENCE", 422)
    cases = []
    for value, asset in await a.references(session, pid, body.case_version_ids, current=True):
        review = await a.latest_review(session, value.id)
        a.require(asset.kind == "case" and review is not None and review.decision == "approved", "SANDBOX_CASE_NOT_REVIEWED")
        from app.test_design import case_plan
        a.require(case_plan(value.content).target_role in body.roles, "SANDBOX_ROLE_OUTSIDE_AUTHORIZATION", 403)
        cases.append({"version_id": value.id, "sha256": value.sha256, "review_id": review.id})
    grant = {"scope": "isolated_synthetic_only", "project_id": pid, "environment_id": row.environment_id,
        "origin": target["origin"], "build_id": target["build_id"], "data_generation": target["data_generation"],
        "roles": sorted(set(body.roles)), "cases": cases, "expires_at": body.expires_at.isoformat(),
        "actor": actor, "decision_reference": body.decision_reference, "created_at": datetime.now(UTC).isoformat()}
    history = row.configuration.get("authorization_history", [])
    row.configuration = {**row.configuration, "technical_only": False, "sandbox_authorization": grant,
        "authorization_history": [*history, grant]}
    row.revision += 1
    await session.flush()
    await install(session, row)
    return row


async def authorize_case(session, pid, target, case_version_id, role):
    if target["technical_only"]:
        return
    grant = target["sandbox_authorization"]
    a.require(role in grant["roles"], "SANDBOX_ROLE_OUTSIDE_AUTHORIZATION", 403)
    ref = next((r for r in grant["cases"] if r["version_id"] == case_version_id), None)
    a.require(ref is not None, "SANDBOX_CASE_OUTSIDE_AUTHORIZATION", 403)
    value, asset = await a.version(session, pid, case_version_id)
    review = await a.latest_review(session, case_version_id)
    a.require(value.number == asset.revision and value.sha256 == ref["sha256"] and review is not None
        and review.id == ref["review_id"] and review.decision == "approved", "SANDBOX_REVIEW_CHANGED")


def identity(adapter):
    paths = [*(Path(inspect.getsourcefile(cls)) for cls in type(adapter).__mro__ if cls is not object), Path(__file__),
        Path(__file__).with_name("delivery_verification.py"), Path(__file__).with_name("order_verification.py")]
    return {str(p.name): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}


def role_credentials(value, origin):
    from urllib.parse import urlsplit
    if not isinstance(value, dict) or not {"username", "password"} <= set(value) <= {"username", "password", "session_state"}:
        return False
    if not all(isinstance(value[k], str) and 0 < len(value[k]) <= 200 for k in ("username", "password")):
        return False
    state = value.get("session_state")
    if state is None:
        return True
    host = urlsplit(origin).hostname
    return (isinstance(state, dict) and set(state) <= {"cookies", "origins"} and len(json.dumps(state)) <= 32000
        and isinstance(state.get("cookies", []), list) and isinstance(state.get("origins", []), list)
        and all(isinstance(c, dict) and c.get("domain", "").lstrip(".") == host for c in state.get("cookies", []))
        and all(isinstance(o, dict) and o.get("origin") == origin for o in state.get("origins", [])))


async def create(session, pid, body, actor):
    await a.lock_scope(session, pid)
    env = await session.get(Environment, body.environment_id)
    a.require(env is not None and env.project_id == pid, "TARGET_ENVIRONMENT_OUTSIDE_PROJECT", 403)
    from app.survey import origin
    origin(env.base_url)
    from urllib.parse import urlsplit
    parsed = urlsplit(env.base_url)
    a.require(parsed.path in {"", "/"} and not parsed.query, "TARGET_BASE_ORIGIN_REQUIRED", 422)
    base = env.base_url.rstrip("/")
    adapters = installed()
    a.require(body.adapter in adapters, "TARGET_ADAPTER_NOT_INSTALLED", 422)
    a.require(body.technical_only, "FORMAL_BUSINESS_APPROVAL_NOT_FROZEN", 423)
    project = await session.get(Project, pid)
    secrets = body.credentials
    a.require({"roles", "verification_key", "preparation_key"} <= set(secrets) <= {"roles", "verification_key", "preparation_key", "accounts"}
        and isinstance(secrets["roles"], dict) and bool(secrets["roles"])
        and set(secrets["roles"]) <= set(project.roles)
        and all(role_credentials(v, base) for v in secrets["roles"].values())
        and all(isinstance(secrets[k], str) and 8 <= len(secrets[k]) <= 200 for k in ("verification_key", "preparation_key")),
        "TARGET_CREDENTIAL_SCHEMA_INVALID", 422)
    accounts = secrets.get("accounts", {})
    a.require(isinstance(accounts, dict) and len(accounts) <= 30 and all(isinstance(ref, str) and 0 < len(ref) <= 100
        and isinstance(value, dict) and value.get("role") in project.roles
        and role_credentials({k: v for k, v in value.items() if k != "role"}, base) for ref, value in accounts.items()),
        "TARGET_ACCOUNT_SCHEMA_INVALID", 422)
    old = await session.scalar(select(ExecutionTarget).where(ExecutionTarget.environment_id == env.id))
    a.require(old is None, "TARGET_ALREADY_CONFIGURED_USE_NEW_ENVIRONMENT")
    row = ExecutionTarget(id=a.identity(), project_id=pid, environment_id=env.id,
        configuration={"adapter": body.adapter, "origin": base, "build_id": body.build_id,
            "data_generation": body.data_generation, "technical_only": True, "created_by": actor,
            "credential_sha256": a.digest(secrets)}, credentials=encrypt(json.dumps(secrets)), enabled=True, revision=1)
    session.add(row)
    await session.flush()
    await install(session, row)
    return row


def select_account(target, role, reference=None):
    if reference is None:
        value = target["secrets"]["roles"].get(role)
    else:
        value = target["secrets"].get("accounts", {}).get(reference)
        a.require(value is not None and value.get("role") == role, "ACCOUNT_REFERENCE_ROLE_MISMATCH", 422)
    a.require(value is not None, "EXECUTION_ACCOUNT_NOT_CONFIGURED")
    return value


async def load(session, pid, target_id, *, check_authorization=True):
    row = await session.get(ExecutionTarget, target_id)
    a.require(row is not None and row.project_id == pid and row.enabled, "TARGET_NOT_AVAILABLE", 403)
    env = await session.get(Environment, row.environment_id)
    a.require(env is not None and env.project_id == pid and env.base_url.rstrip("/") == row.configuration["origin"],
        "TARGET_ENVIRONMENT_DRIFT")
    adapter = installed().get(row.configuration["adapter"])
    a.require(adapter is not None, "TARGET_ADAPTER_NOT_INSTALLED")
    data = {**row.configuration, "id": row.id, "revision": row.revision,
        "secrets": json.loads(decrypt(row.credentials))}
    a.require(a.digest(data["secrets"]) == data["credential_sha256"], "TARGET_CREDENTIAL_DRIFT")
    if not data["technical_only"] and check_authorization:
        grant = data.get("sandbox_authorization", {})
        a.require(grant.get("scope") == "isolated_synthetic_only" and grant.get("project_id") == pid
            and grant.get("environment_id") == row.environment_id and grant.get("origin") == data["origin"]
            and grant.get("build_id") == data["build_id"] and grant.get("data_generation") == data["data_generation"],
            "SANDBOX_AUTHORIZATION_INVALID", 403)
        a.require(datetime.fromisoformat(grant["expires_at"]) > datetime.now(UTC), "SANDBOX_AUTHORIZATION_EXPIRED", 403)
    return row, adapter, data


async def build(environment):
    from app.db import db_session
    async with db_session(fenced=False) as session:
        row = await session.scalar(select(ExecutionTarget).where(ExecutionTarget.environment_id == environment["id"]))
        a.require(row is not None, "TARGET_NOT_AVAILABLE")
        _, adapter, target = await load(session, row.project_id, row.id)
    facts = await adapter.build(target)
    a.require(facts.get("data_generation") == target["data_generation"], "TARGET_DATA_GENERATION_DRIFT")
    return {"build_id": facts["build_id"]}


async def verification_handler(*args):
    from app.execution_runtime import verify
    return await verify(*args)


async def assertion_handler(case, scope, evidence):
    from app.delivery_verification import evaluate
    return evaluate(case, scope, evidence)


async def evidence_handler(*args, **kwargs):
    from app.delivery_verification import capture
    return capture(*args, **kwargs)


async def preparation_handler(*args, **kwargs):
    from app.execution_preparation import run
    return await run(*args, **kwargs)


async def execution_handler(*args, **kwargs):
    from app.execution_operation import run
    return await run(*args, **kwargs)


async def install(session, row):
    from app.execution_admission import Capability, CAPABILITIES
    _, adapter, target = await load(session, row.project_id, row.id)
    configuration = {**row.configuration, "target_id": row.id, "revision": row.revision, "implementation": identity(adapter)}
    for kind, handler in {"build": build, "verification": verification_handler,
            "assertion": assertion_handler, "evidence": evidence_handler, "preparation": preparation_handler,
            "execution": execution_handler}.items():
        schema = adapter.seed_schema.model_json_schema() if kind == "preparation" else {"type": "object", "additionalProperties": False}
        cap = Capability(kind, f"target.{row.id}.{kind}", "1", handler, configuration,
            schema, {"type": "object"})
        CAPABILITIES[(kind, cap.name, "1")] = cap


async def refresh(session, environment_id):
    row = await session.scalar(select(ExecutionTarget).where(ExecutionTarget.environment_id == environment_id))
    if row is not None:
        from app.execution_admission import CAPABILITIES
        for key in list(CAPABILITIES):
            if key[1].startswith(f"target.{row.id}."):
                CAPABILITIES.pop(key)
        if row.enabled:
            await install(session, row)
