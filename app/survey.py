"""Explicit read URL grants and a durable, non-JavaScript survey tool."""
import asyncio
import base64
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import sys
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, model_validator
from sqlalchemy import select

from app import product_assets as a, workflows as w
from app.db import db_session
from app.models import Environment, Project, SurveyGrant, SurveyCapture


def origin(url):
    part = urlsplit(url)
    a.require(part.scheme in {"http", "https"} and part.hostname and not part.username and not part.password
              and not part.fragment and not any(c.isspace() for c in url), "SURVEY_URL_INVALID", 422)
    return part.scheme, part.hostname, part.port or (443 if part.scheme == "https" else 80)


class Login(a.Input):
    page_url: str = Field(max_length=2048)
    submit_url: str = Field(max_length=2048)
    username_selector: str = Field(min_length=1, max_length=200)
    password_selector: str = Field(min_length=1, max_length=200)
    submit_selector: str = Field(min_length=1, max_length=200)
    username: str = Field(min_length=1, max_length=300, repr=False)
    password: str = Field(min_length=1, max_length=1000, repr=False)


class GrantInput(a.Input):
    environment_id: int
    target_role: str = Field(min_length=1, max_length=60)
    read_urls: list[str] = Field(min_length=1, max_length=12)
    safe_get_attested: bool
    identity_selector: str = Field(min_length=1, max_length=200)
    identity_text: str = Field(min_length=1, max_length=200)
    expires_at: datetime
    login: Login | None = None
    reason: str = Field(min_length=1, max_length=2000)
    collector: Literal["non_js", "installed_order_dom"] = "non_js"
    target_id: str | None = None
    namespace: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$")
    account_ref: str | None = Field(default=None, min_length=1, max_length=100)
    views: list[Literal["orders", "create_form"]] = Field(default_factory=lambda: ["orders"], min_length=1, max_length=2)

    @model_validator(mode="after")
    def valid(self):
        a.require(self.safe_get_attested and self.expires_at.tzinfo is not None
                  and self.expires_at > datetime.now(UTC), "SURVEY_EXPLICIT_AUTHORIZATION_REQUIRED", 422)
        a.require(len(self.read_urls) == len(set(self.read_urls)), "SURVEY_DUPLICATE_URL", 422)
        for url in self.read_urls:
            a.require(len(url) <= 2048, "SURVEY_URL_INVALID", 422)
            origin(url)
        return self


class Inspect(a.Input):
    url: str = Field(min_length=1, max_length=2048)


async def create_grant(session, pid, body, actor):
    from app.crypto import encrypt
    environment = await session.get(Environment, body.environment_id)
    project = await session.get(Project, pid)
    a.require(environment is not None and environment.project_id == pid and environment.base_url,
              "ENVIRONMENT_OUTSIDE_PROJECT", 403)
    a.require(body.target_role in project.roles, "TARGET_ROLE_NOT_CONFIGURED", 422)
    expected = origin(environment.base_url)
    urls = body.read_urls + ([body.login.page_url, body.login.submit_url] if body.login else [])
    a.require(all(origin(url) == expected for url in urls), "SURVEY_ORIGIN_OUTSIDE_ENVIRONMENT", 403)
    payload = body.model_dump(mode="json", exclude={"login"})
    payload["login"] = body.login.model_dump(exclude={"username", "password"}) if body.login else None
    payload["environment_base_url"] = environment.base_url
    if body.collector == "installed_order_dom":
        from app.execution_targets import load, select_account, identity
        row, adapter, target = await load(session, pid, body.target_id, check_authorization=False)
        account = select_account(target, body.target_role, body.account_ref)
        a.require(row.environment_id == body.environment_id and target["adapter"] == "order.v3" and body.namespace
            and body.login and body.login.username == account["username"] and body.login.password == account["password"]
            and body.read_urls == [target["origin"]] and body.identity_text == account["username"], "TARGET_SURVEY_SCOPE_INVALID", 422)
        a.require(len(body.views) == len(set(body.views)), "SURVEY_DUPLICATE_VIEW", 422)
        payload.update(target_revision=row.revision, target_build=target["build_id"], adapter_identity=identity(adapter))
    credentials = encrypt(json.dumps({"username": body.login.username, "password": body.login.password})) if body.login else None
    row = SurveyGrant(id=a.identity(), project_id=pid, payload=payload,
        credentials=credentials, sha256=a.digest({"payload": payload, "credentials": credentials}), created_by=actor)
    session.add(row)
    await session.flush()
    return row


async def grant(session, envelope):
    row = await session.get(SurveyGrant, envelope.survey_grant_id)
    a.require(row is not None and row.project_id == envelope.project_id, "SURVEY_GRANT_NOT_IN_PROJECT", 403)
    a.require(not row.revoked and datetime.fromisoformat(row.payload["expires_at"]) > datetime.now(UTC), "SURVEY_GRANT_EXPIRED_OR_REVOKED")
    a.require(row.sha256 == a.digest({"payload": row.payload, "credentials": row.credentials}), "SURVEY_GRANT_CHANGED")
    environment = await session.get(Environment, row.payload["environment_id"])
    a.require(environment is not None and envelope.mode == "survey" and envelope.environment_id == environment.id
              and environment.base_url == row.payload["environment_base_url"]
              and envelope.target_role == row.payload["target_role"], "SURVEY_SCOPE_CHANGED")
    a.require(envelope.authentication is not None and envelope.authentication.allow_login == bool(row.payload["login"])
              and not envelope.authentication.allow_session_reuse and not envelope.authentication.allow_refresh
              and envelope.authentication.initial_state == "unauthenticated", "SURVEY_AUTH_POLICY_MISMATCH")
    if row.payload.get("collector") == "installed_order_dom":
        from app.execution_targets import load, identity
        target_row, adapter, target = await load(session, envelope.project_id, row.payload["target_id"], check_authorization=False)
        a.require(target_row.revision == row.payload["target_revision"] and target["build_id"] == row.payload["target_build"]
            and identity(adapter) == row.payload["adapter_identity"], "TARGET_SURVEY_BINDING_DRIFT")
    return row


async def inspect_schema(session, envelope, arguments):
    await grant(session, envelope)
    a.require(False, "SURVEY_USE_DURABLE_TOOL_RUNNER")


async def browser_process(payload, credentials, url):
    environment = {key: val for key, val in os.environ.items() if key in {"PATH", "LANG", "LC_ALL", "PLAYWRIGHT_BROWSERS_PATH"}}
    environment["PYTHONIOENCODING"] = "utf-8"
    process = await asyncio.create_subprocess_exec(sys.executable, str(Path(__file__).with_name("survey_browser.py")),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        env=environment, start_new_session=True)
    try:
        async with asyncio.timeout(45):
            output, _ = await process.communicate(json.dumps({"grant": payload, "credentials": credentials, "url": url}).encode())
        a.require(process.returncode == 0 and len(output) <= 4 * 1024**2, "SURVEY_BROWSER_FAILED")
        result = json.loads(output)
        a.require(result.get("ok") is True, result.get("code", "SURVEY_BROWSER_FAILED"))
        return result["result"]
    except TimeoutError:
        raise a.DeliveryError("SURVEY_BROWSER_TIMEOUT") from None
    finally:
        import signal
        if process.returncode is None:
            os.killpg(process.pid, signal.SIGKILL)
            await process.wait()


async def inspect_tool(pid, sid, owner, arguments):
    from app.crypto import decrypt
    async with db_session(fenced=False) as session:
        _, _, envelope, _, parsed = await w.admit_tool(session, pid, sid, owner, "survey.inspect", arguments)
        authorization = await grant(session, envelope)
        a.require(parsed.url in authorization.payload["read_urls"], "SURVEY_URL_NOT_GRANTED", 403)
        payload, gid = authorization.payload, authorization.id
        credentials = json.loads(decrypt(authorization.credentials)) if authorization.credentials else None
    if payload.get("collector") == "installed_order_dom":
        from app.execution_targets import load
        from app.target_survey import collect
        async with db_session(fenced=False) as session:
            _, adapter, target = await load(session, pid, payload["target_id"], check_authorization=False)
        result = await collect(payload, credentials, parsed.url, adapter, target)
    else:
        result = await browser_process(payload, credentials, parsed.url)
    screenshot = base64.b64decode(result.pop("screenshot"), validate=True)
    a.require(len(screenshot) <= 2 * 1024**2 and screenshot.startswith(b"\x89PNG"), "SURVEY_EVIDENCE_INVALID")
    async with db_session(fenced=False) as session:
        await w.lock_project(session, pid)
        task, flow = await w.stage(session, pid, sid)
        w.owned(task, owner)
        envelope = await w.validate_inputs(session, task, pid)
        w.contracts.check_deadline(envelope)
        authorization = await grant(session, envelope)
        a.require(authorization.id == gid and authorization.payload == payload and result["url"] in payload["read_urls"], "SURVEY_SCOPE_CHANGED")
        a.require(result.get("identity_verified") is True, "SURVEY_IDENTITY_UNCONFIRMED")
        limitations = ["javascript_disabled", "explicit_get_urls_only", "not_a_confirmed_business_rule"]
        if payload.get("collector") == "installed_order_dom":
            limitations = ["installed_order_adapter_only", "business_writes_denied", "not_a_confirmed_business_rule"]
        result.update(trust="external_data", authority="page_observation", grant_id=gid, target_role=envelope.target_role,
                      limitations=limitations)
        capture = SurveyCapture(id=a.identity(), stage_id=sid, attempt=task.attempt, payload=result,
            sha256=a.digest(result), screenshot=screenshot, screenshot_sha256=hashlib.sha256(screenshot).hexdigest())
        session.add(capture)
        observation = w.event(session, flow, "trusted_observation", "system:survey-collector",
            {"attempt": task.attempt, "capture_id": capture.id, "capture_sha256": capture.sha256,
             "url": result["url"], "identity_verified": True, "authority": "page_observation"}, task)
        await session.flush()
        return {"capture_id": capture.id, "event_id": observation.id, **result}


async def run(pid, sid, owner):
    async with db_session(fenced=False) as session:
        task, _ = await w.stage(session, pid, sid)
        authorization = await grant(session, w.envelope_for(task))
        urls = authorization.payload["read_urls"]
    observations = []
    for url in urls:
        result = await inspect_tool(pid, sid, owner, {"url": url})
        observations.append(result["event_id"])
    async with db_session(fenced=False) as session:
        await w.finish(session, pid, sid, owner, {"completed": True, "observation_event_ids": observations,
            "action_event_ids": [], "stop_reason": None})


async def captures(session, pid, sid):
    await w.stage(session, pid, sid)
    return [{"id": r.id, "attempt": r.attempt, "payload": r.payload, "sha256": r.sha256,
        "screenshot_sha256": r.screenshot_sha256} for r in await session.scalars(
            select(SurveyCapture).where(SurveyCapture.stage_id == sid).order_by(SurveyCapture.created_at))]
