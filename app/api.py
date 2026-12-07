"""REST + SSE API. Thin layer over models/engine — no business logic here beyond
project scoping and kicking off runs."""

from __future__ import annotations

import asyncio
import csv
import io
import re
import time
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

from fastapi import APIRouter, Depends, File, HTTPException, Request, Response, UploadFile
from fastapi.responses import StreamingResponse
from sqlalchemy import delete, func, select
from sse_starlette.sse import EventSourceResponse

from app import auth, excel, feishu, feishu_notify, mailer, notify
from app.celery_app import enqueue_push
from app.config import get_settings
from app.network_policy import PolicyInput, load_policy, compile_policy, KEY_PREFIX, policy_hash
from app.schemas import CancellationResolution, RecoveryDecision, ExecutionPreviewIn
from app.crypto import decrypt, encrypt, secret_configured
from app.gitlab_client import GitLabClient
from app.gitlab_sync import resolve_token
from app.db import db_session
from app.engine import run_suite
from app.models import (
    Credential,
    Environment,
    FeedbackItem,
    Invite,
    Issue,
    IssueComment,
    Notification,
    Project,
    ProjectMember,
    Run,
    RunResult,
    RunAttempt,
    TestCase,
    TestSuite,
    User,
)
from app.schemas import (
    ChangePasswordIn,
    CredentialCaptureIn,
    CredentialIn,
    EnvironmentIn,
    EnvironmentPatch,
    FeishuSettingsIn,
    ForgotIn,
    GitLabConfigIn,
    GitlabTokenIn,
    InviteAcceptIn,
    InviteIn,
    IssueCommentIn,
    IssueIn,
    IssuePatch,
    LlmSettingsIn,
    LlmProbeIn,
    LoginIn,
    MemberIn,
    MemberPatch,
    ProjectIn,
    ProjectPatch,
    ResetIn,
    RolesIn,
    RunIn,
    RunPatch,
    SuiteAssignIn,
    SuiteIn,
    SuitePatch,
    TestCaseIn,
    TestCasePatch,
    UserPatch,
)

# cadence -> timedelta for computing a suite's next due date (None = no reminders)
_CADENCE = {
    "daily": timedelta(days=1),
    "weekly": timedelta(weeks=1),
    "biweekly": timedelta(weeks=2),
    "monthly": timedelta(days=30),
}


def _next_due(cadence: str, frm: datetime | None = None) -> datetime | None:
    delta = _CADENCE.get(cadence)
    if delta is None:
        return None
    return (frm or datetime.now(UTC)) + delta


# public routes (login / invite / config) — no login gate
public = APIRouter(prefix="/api")
# everything else requires login when auth_enabled (require_user is a no-op otherwise)
router = APIRouter(prefix="/api", dependencies=[Depends(auth.require_user)])
artifact_router = APIRouter(dependencies=[Depends(auth.require_user)])

# keep strong refs to background run tasks so they aren't garbage-collected mid-run
_TASKS: set[asyncio.Task] = set()

ROLE_RANK = {"viewer": 1, "editor": 2, "owner": 3}


async def _project_access(request: Request, pid: int, min_role: str) -> str:
    """Resolve the caller's effective role on a project and enforce a minimum.
    Admins (and everyone, while auth is disabled) get 'owner'. Raises 403/404."""
    from app.models import ProjectMember

    settings = get_settings()
    if not settings.auth_enabled:
        return "owner"
    user = await auth.current_user(request)
    if user is None:
        raise HTTPException(401, "authentication required")
    # shared workspace: any logged-in user has full access (login gate only, no RBAC)
    if user.is_admin or settings.shared_workspace:
        return "owner"
    async with db_session() as s:
        m = (
            (
                await s.execute(
                    select(ProjectMember).where(
                        ProjectMember.project_id == pid, ProjectMember.user_id == user.id
                    )
                )
            )
            .scalars()
            .first()
        )
    role = m.role if m else None
    if role is None or ROLE_RANK.get(role, 0) < ROLE_RANK[min_role]:
        raise HTTPException(403, f"requires {min_role} on this project")
    return role


# ---- auth ----
def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def _expired(dt: datetime | None) -> bool:
    """tz-safe expiry check (SQLite hands back naive datetimes; treat them as UTC)."""
    if dt is None:
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt < datetime.now(UTC)


def _user(u: User) -> dict:
    return {
        "id": u.id,
        "email": u.email,
        "name": u.name,
        "is_admin": u.is_admin,
        "onboarded_at": _iso(u.onboarded_at),
    }


@public.get("/config")
async def public_config() -> dict:
    s = get_settings()
    return {
        "auth_enabled": s.auth_enabled,
        "local_review_only": s.local_review_only,
        "delivery_workflow_enabled": s.enable_delivery_workflow,
        "delivery_execution_enabled": s.enable_delivery_workflow and s.delivery_execution_enabled,
        "local_workflow_only": s.local_workflow_only,
        "shared_workspace": s.shared_workspace,
        "public_base_url": s.public_base_url,
        # optional integrations — the SPA hides their UI when disabled
        "gitlab_enabled": s.enable_gitlab,
        "feishu_enabled": s.enable_feishu,
        "knowledge_enabled": s.enable_knowledge,
        "memory_enabled": s.enable_memory,
        "fault_analysis_enabled": s.enable_fault_analysis,
        "parallel_review_enabled": s.enable_parallel_review,
    }


def _require_feature(enabled: bool, name: str) -> None:
    """404 for endpoints of an integration this server has switched off."""
    if not enabled:
        raise HTTPException(404, f"{name} integration is disabled (see ENABLE_* in .env)")


def _set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        auth.COOKIE_NAME,
        token,
        httponly=True,
        samesite="lax",
        secure=get_settings().app_env == "production",
        max_age=get_settings().jwt_ttl_hours * 3600,
    )


@public.post("/auth/login")
async def login(body: LoginIn, response: Response) -> dict:
    async with db_session() as s:
        u = (
            (await s.execute(select(User).where(User.email == body.email.strip().lower())))
            .scalars()
            .first()
        )
        if u is None or not u.is_active or not auth.verify_password(body.password, u.password_hash):
            raise HTTPException(401, "invalid email or password")
        u.last_login_at = datetime.now(UTC)
        token = auth.create_session_token(u.id)
        payload = _user(u)
    _set_session_cookie(response, token)
    return payload


@public.post("/auth/logout")
async def logout(response: Response) -> dict:
    response.delete_cookie(auth.COOKIE_NAME)
    return {"ok": True}


@public.get("/auth/me")
async def me(request: Request) -> dict | None:
    u = await auth.current_user(request)
    return _user(u) if u else None


@public.post("/auth/onboarded")
async def set_onboarded(request: Request) -> dict:
    """Mark the guided first-run flow as seen (finished OR skipped — either way we
    stop opening it). No-op without a session, e.g. an auth-disabled instance, where
    the frontend keeps the flag in localStorage instead."""
    u = await auth.current_user(request)
    if u is None:
        return {"onboarded_at": None}
    async with db_session() as s:
        row = await s.get(User, u.id)
        if row is None:
            return {"onboarded_at": None}
        if row.onboarded_at is None:
            row.onboarded_at = datetime.now(UTC)
        return {"onboarded_at": _iso(row.onboarded_at)}


# ---- password reset ----
# ponytail: per-process throttle on "forgot password" so the endpoint can't be used to
# mailbomb an address. Good enough with a handful of workers; move to Redis if it grows.
_FORGOT_SENT_AT: dict[str, float] = {}
FORGOT_MIN_INTERVAL_S = 60.0


def _forgot_throttled(email: str) -> bool:
    now = time.monotonic()
    last = _FORGOT_SENT_AT.get(email)
    if last is not None and now - last < FORGOT_MIN_INTERVAL_S:
        return True
    _FORGOT_SENT_AT[email] = now
    return False


def _reset_link(token: str) -> str:
    base = get_settings().public_base_url.rstrip("/")
    return f"{base}/reset/{token}" if base else f"/reset/{token}"


async def _send_reset(info: dict) -> dict:
    """Email a minted reset link. The link is returned either way, so an admin can hand
    it over directly when the relay is unreachable (same shape as an invite)."""
    subject, body = mailer.reset_email_body(info["link"], auth.RESET_TTL_HOURS)
    return {**info, "emailed": await mailer.send_email(info["email"], subject, body)}


@public.post("/auth/forgot")
async def forgot_password(body: ForgotIn) -> dict:
    """Email a reset link. Always {"ok": True} — the response must not reveal whether
    an account exists for that address."""
    email = body.email.strip().lower()
    if _forgot_throttled(email):
        return {"ok": True}
    async with db_session() as s:
        u = (await s.execute(select(User).where(User.email == email))).scalars().first()
        info = (
            {"email": u.email, "link": _reset_link(auth.create_reset_token(u))}
            if (u and u.is_active)
            else None
        )
    if info:  # SMTP outside the session — the relay can take seconds
        await _send_reset(info)
    return {"ok": True}


@public.post("/auth/reset")
async def reset_password(body: ResetIn, response: Response) -> dict:
    """Consume a reset link: set the new password and sign the user straight in."""
    claim = auth.decode_reset_token(body.token)
    if claim is None:
        raise HTTPException(400, "this reset link is invalid or has expired")
    uid, fingerprint = claim
    async with db_session() as s:
        u = await s.get(User, uid)
        if u is None or not u.is_active:
            raise HTTPException(400, "this reset link is invalid or has expired")
        if auth.pw_fingerprint(u.password_hash) != fingerprint:
            raise HTTPException(400, "this reset link has already been used")
        u.password_hash = auth.hash_password(body.password)
        u.last_login_at = datetime.now(UTC)
        token = auth.create_session_token(u.id)
        payload = _user(u)
    _set_session_cookie(response, token)
    return payload


@router.post("/auth/change-password")
async def change_password(body: ChangePasswordIn, request: Request) -> dict:
    """Change your own password (requires the current one)."""
    me_user = await auth.current_user(request)
    if me_user is None:
        raise HTTPException(401, "authentication required")
    async with db_session() as s:
        u = await s.get(User, me_user.id)
        if u is None or not auth.verify_password(body.old_password, u.password_hash):
            raise HTTPException(400, "current password is incorrect")
        u.password_hash = auth.hash_password(body.new_password)
    return {"ok": True}


# ---- admin: users + invites ----
@router.get("/admin/users", dependencies=[Depends(auth.require_admin)])
async def list_users() -> list[dict]:
    async with db_session() as s:
        rows = (await s.execute(select(User).order_by(User.id))).scalars().all()
        return [
            {**_user(u), "is_active": u.is_active, "last_login_at": _iso(u.last_login_at)}
            for u in rows
        ]


@router.post("/admin/users/invite", dependencies=[Depends(auth.require_admin)])
async def invite_user(body: InviteIn, request: Request) -> dict:
    email = body.email.strip().lower()
    inviter = await auth.current_user(request)
    async with db_session() as s:
        exists = (
            await s.execute(select(func.count()).select_from(User).where(User.email == email))
        ).scalar_one()
        if exists:
            raise HTTPException(400, "a user with this email already exists")
        token = auth.new_invite_token()
        s.add(
            Invite(
                email=email,
                token=token,
                project_id=body.project_id,
                project_role=body.project_role,
                is_admin=body.is_admin,
                invited_by=inviter.id if inviter else None,
                expires_at=datetime.now(UTC) + timedelta(days=7),
            )
        )
    base = get_settings().public_base_url.rstrip("/")
    link = f"{base}/invite/{token}" if base else f"/invite/{token}"
    subject, mailbody = mailer.invite_email_body(inviter.email if inviter else "TraceCase", link)
    sent = await mailer.send_email(email, subject, mailbody)
    return {"email": email, "link": link, "emailed": sent}


@router.post("/admin/users/{uid}/reset-password", dependencies=[Depends(auth.require_admin)])
async def admin_reset_password(uid: int) -> dict:
    """Send a locked-out user a reset link. Admins never see or set the password itself —
    the link is single-use and expires, so it beats handing out a temporary one."""
    async with db_session() as s:
        u = await s.get(User, uid)
        if u is None:
            raise HTTPException(404, "user not found")
        if not u.is_active:
            raise HTTPException(400, "user is disabled — enable them first")
        info = {"email": u.email, "link": _reset_link(auth.create_reset_token(u))}
    return await _send_reset(info)


@router.patch("/admin/users/{uid}", dependencies=[Depends(auth.require_admin)])
async def update_user(uid: int, body: UserPatch) -> dict:
    async with db_session() as s:
        u = await s.get(User, uid)
        if u is None:
            raise HTTPException(404, "user not found")
        for k, v in body.model_dump(exclude_none=True).items():
            setattr(u, k, v)
        await s.flush()
        return {**_user(u), "is_active": u.is_active}


# ---- admin: system settings ----
def _feishu_status(cfg: dict) -> dict:
    """Public-safe view of the Feishu config (secrets shown only as *_set booleans)."""
    return {
        "app_id": cfg["app_id"],
        "app_secret_set": bool(cfg["app_secret"]),
        "verification_token_set": bool(cfg["verification_token"]),
        "api_base": cfg["api_base"],
        "auto_answer_detected": cfg["auto_answer_detected"],
    }


def _llm_status(cfg) -> dict:
    """Public-safe view of the effective LLM config (key shown only as a boolean)."""
    return {
        "base_url": cfg.base_url,
        "model": cfg.model,
        "agent_model": cfg.agent_model,
        "api_key_set": bool(cfg.api_key),
    }


@router.get("/admin/settings", dependencies=[Depends(auth.require_admin)])
async def get_admin_settings() -> dict:
    from app.llm import llm_config
    from app.settings_store import GITLAB_TOKEN_KEY, has_setting

    async with db_session() as s:
        token_set = await has_setting(s, GITLAB_TOKEN_KEY)
        feishu_cfg = await feishu.resolve_config(s)
    return {
        "llm": _llm_status(await llm_config()),
        "llm_probe_enabled": get_settings().enable_llm_probe,
        "llm_budget": {
            "enabled": get_settings().enable_llm_budget,
            "request_timeout_s": get_settings().llm_request_timeout_s,
            "max_attempts": get_settings().llm_max_attempts,
        },
        "gitlab_token_set": token_set or bool(get_settings().gitlab_token),
        "feishu": _feishu_status(feishu_cfg),
    }


@router.post("/admin/settings/llm/probe", dependencies=[Depends(auth.require_admin)])
async def probe_admin_llm(body: LlmProbeIn) -> dict:
    if not get_settings().enable_llm_probe:
        raise HTTPException(404, "Model detection is disabled")
    from app.llm import llm_config
    from app.llm_probe import candidate_config, probe

    try:
        cfg = candidate_config(body, await llm_config())
        from app.llm import checked_config

        checked_config(cfg)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return await probe(cfg, check_vision=body.check_vision, timeout_s=body.timeout_s)


@router.put("/admin/settings/llm", dependencies=[Depends(auth.require_admin)])
async def set_admin_llm(body: LlmSettingsIn) -> dict:
    """Set the platform's underlying model at runtime. Non-secret fields: None keeps,
    "" clears the override (falls back to env). The API key is write-only."""
    from app import llm as llm_mod
    from app.settings_store import set_setting

    if get_settings().app_env == "production":
        from app.deployment import DeploymentError, validate_model

        current = await llm_mod.llm_config()
        settings = get_settings()
        try:
            validate_model(settings,
                current.base_url if body.base_url is None else body.base_url.strip() or settings.gateway_base_url,
                body.api_key.strip() if body.api_key else current.api_key,
                current.model if body.model is None else body.model.strip() or settings.gateway_model)
        except DeploymentError as exc:
            raise HTTPException(400, str(exc)) from None

    async with db_session() as s:
        for value, key in (
            (body.base_url, llm_mod.LLM_BASE_URL_KEY),
            (body.model, llm_mod.LLM_MODEL_KEY),
            (body.agent_model, llm_mod.LLM_AGENT_MODEL_KEY),
        ):
            if value is not None:
                await set_setting(s, key, value.strip(), secret=False)
        if body.api_key:
            if not secret_configured():
                raise HTTPException(400, "TRACECASE_SECRET_KEY not configured — cannot store key")
            await set_setting(s, llm_mod.LLM_API_KEY_KEY, body.api_key.strip(), secret=True)
    llm_mod.invalidate_llm_cache()
    return _llm_status(await llm_mod.llm_config())


@router.put("/admin/settings/gitlab-token", dependencies=[Depends(auth.require_admin)])
async def set_admin_gitlab_token(body: GitlabTokenIn) -> dict:
    from app.settings_store import GITLAB_TOKEN_KEY, set_setting

    _require_feature(get_settings().enable_gitlab, "GitLab")
    if body.token and not secret_configured():
        raise HTTPException(400, "TRACECASE_SECRET_KEY not configured — cannot store token")
    async with db_session() as s:
        await set_setting(s, GITLAB_TOKEN_KEY, body.token.strip(), secret=True)
    return {"gitlab_token_set": bool(body.token.strip())}


@router.put("/admin/settings/feishu", dependencies=[Depends(auth.require_admin)])
async def set_admin_feishu(body: FeishuSettingsIn) -> dict:
    from app.settings_store import set_setting

    _require_feature(get_settings().enable_feishu, "Feishu")
    async with db_session() as s:
        if body.app_id is not None:
            await set_setting(s, "feishu_app_id", body.app_id.strip(), secret=False)
        if body.api_base is not None:
            await set_setting(s, "feishu_api_base", body.api_base.strip(), secret=False)
        if body.auto_answer_detected is not None:
            await set_setting(
                s,
                "feishu_auto_answer_detected",
                "true" if body.auto_answer_detected else "false",
                secret=False,
            )
        # Secrets: only overwrite when a non-empty value is provided (blank keeps existing).
        for value, key in (
            (body.app_secret, "feishu_app_secret"),
            (body.verification_token, "feishu_verification_token"),
        ):
            if value:
                if not secret_configured():
                    raise HTTPException(
                        400, "TRACECASE_SECRET_KEY not configured — cannot store secret"
                    )
                await set_setting(s, key, value.strip(), secret=True)
        cfg = await feishu.resolve_config(s)
    return _feishu_status(cfg)


# ---- invite acceptance (public) ----
@public.get("/invite/{token}")
async def get_invite(token: str) -> dict:
    async with db_session() as s:
        inv = (await s.execute(select(Invite).where(Invite.token == token))).scalars().first()
        if inv is None or inv.accepted_at is not None:
            raise HTTPException(404, "invite not found or already used")
        if _expired(inv.expires_at):
            raise HTTPException(410, "invite expired")
        return {"email": inv.email, "is_admin": inv.is_admin, "project_id": inv.project_id}


@public.post("/invite/{token}/accept")
async def accept_invite(token: str, body: InviteAcceptIn, response: Response) -> dict:
    async with db_session() as s:
        inv = (await s.execute(select(Invite).where(Invite.token == token))).scalars().first()
        if inv is None or inv.accepted_at is not None:
            raise HTTPException(404, "invite not found or already used")
        if _expired(inv.expires_at):
            raise HTTPException(410, "invite expired")
        u = User(
            email=inv.email,
            name=body.name or inv.email.split("@")[0],
            password_hash=auth.hash_password(body.password),
            is_admin=inv.is_admin,
            is_active=True,
        )
        s.add(u)
        await s.flush()
        if inv.project_id is not None:
            s.add(ProjectMember(project_id=inv.project_id, user_id=u.id, role=inv.project_role))
        inv.accepted_at = datetime.now(UTC)
        token_str = auth.create_session_token(u.id)
        payload = _user(u)
    _set_session_cookie(response, token_str)
    return payload


# ---- project members ----
@router.get("/projects/{pid}/members")
async def list_members(pid: int, request: Request) -> list[dict]:
    await _project_access(request, pid, "viewer")
    async with db_session() as s:
        rows = (
            await s.execute(
                select(ProjectMember, User)
                .join(User, User.id == ProjectMember.user_id)
                .where(ProjectMember.project_id == pid)
                .order_by(ProjectMember.id)
            )
        ).all()
        return [
            {"user_id": u.id, "email": u.email, "name": u.name, "role": m.role} for m, u in rows
        ]


@router.get("/projects/{pid}/assignable-users")
async def assignable_users(pid: int, request: Request, q: str = "") -> list[dict]:
    """Active users (with an account) not already members — powers the member search picker."""
    await _project_access(request, pid, "owner")
    async with db_session() as s:
        member_ids = (
            (await s.execute(select(ProjectMember.user_id).where(ProjectMember.project_id == pid)))
            .scalars()
            .all()
        )
        query = select(User).where(User.is_active.is_(True))
        ql = q.strip().lower()
        if ql:
            like = f"%{ql}%"
            query = query.where(
                func.lower(User.email).like(like)
                | func.lower(func.coalesce(User.name, "")).like(like)
            )
        if member_ids:
            query = query.where(User.id.not_in(member_ids))
        rows = (await s.execute(query.order_by(User.email).limit(10))).scalars().all()
        return [{"id": u.id, "email": u.email, "name": u.name} for u in rows]


@router.post("/projects/{pid}/members")
async def add_member(pid: int, body: MemberIn, request: Request) -> dict:
    await _project_access(request, pid, "owner")
    async with db_session() as s:
        await _get_project_or_404(s, pid)
        u = (
            (await s.execute(select(User).where(User.email == body.email.strip().lower())))
            .scalars()
            .first()
        )
        if u is None:
            raise HTTPException(404, "no user with that email (invite them first)")
        existing = (
            (
                await s.execute(
                    select(ProjectMember).where(
                        ProjectMember.project_id == pid, ProjectMember.user_id == u.id
                    )
                )
            )
            .scalars()
            .first()
        )
        if existing:
            existing.role = body.role
        else:
            s.add(ProjectMember(project_id=pid, user_id=u.id, role=body.role))
        return {"user_id": u.id, "email": u.email, "name": u.name, "role": body.role}


@router.patch("/projects/{pid}/members/{uid}")
async def update_member(pid: int, uid: int, body: MemberPatch, request: Request) -> dict:
    await _project_access(request, pid, "owner")
    async with db_session() as s:
        m = (
            (
                await s.execute(
                    select(ProjectMember).where(
                        ProjectMember.project_id == pid, ProjectMember.user_id == uid
                    )
                )
            )
            .scalars()
            .first()
        )
        if m is None:
            raise HTTPException(404, "member not found")
        m.role = body.role
        return {"user_id": uid, "role": body.role}


@router.delete("/projects/{pid}/members/{uid}")
async def remove_member(pid: int, uid: int, request: Request) -> dict:
    await _project_access(request, pid, "owner")
    async with db_session() as s:
        m = (
            (
                await s.execute(
                    select(ProjectMember).where(
                        ProjectMember.project_id == pid, ProjectMember.user_id == uid
                    )
                )
            )
            .scalars()
            .first()
        )
        if m is not None:
            await s.delete(m)
    return {"removed": uid}


def _project(p: Project) -> dict:
    return {
        "id": p.id,
        "name": p.name,
        "base_url": p.base_url,
        "has_login_state": bool(p.login_state),
        "gitlab_project": p.gitlab_project,
        "case_timeout_s": p.case_timeout_s,
        "case_max_steps": p.case_max_steps,
        "run_concurrency": p.run_concurrency,
        "roles": p.roles or [],
        "feishu_chat_id": p.feishu_chat_id,
        "feishu_bitable_bound": bool(p.feishu_bitable_app_token and p.feishu_bitable_table_id),
    }


def _gitlab_web_url(project_ref: str | None, iid: int | None) -> str | None:
    """Best-effort browser URL for a synced GitLab issue (derives web host from the API base)."""
    if not project_ref or not iid:
        return None
    host = get_settings().gitlab_base_url.split("/api/v4", 1)[0].rstrip("/")
    return f"{host}/{project_ref}/-/issues/{iid}"


class LastResult(NamedTuple):
    """A case's most recent verdict — status, the run it came from, when it ran."""

    status: str
    run_id: int
    at: datetime | None


def _case(c: TestCase, last: LastResult | None = None) -> dict:
    return {
        "id": c.id,
        "project_id": c.project_id,
        # How this case last did. The cases table shows 通过/失败 + when + a link to that
        # report, so "is this case OK?" is answerable without opening every run.
        "last_status": last.status if last else None,  # passed|failed|error, None = never run
        "last_run_id": last.run_id if last else None,
        "last_run_at": _iso(last.at) if last else None,
        "case_key": c.case_key,
        "name": c.name,
        "module": c.module,
        "priority": c.priority,
        "type": c.type,
        "status": c.status,
        "owner": c.owner,
        "role": c.role,
        "references": c.references or "",
        "preconditions": c.preconditions or "",
        "prompt": c.prompt,
        "steps": c.steps or [],
        "test_data": c.test_data or "",
        "expected": c.expected,
        "assertions": c.assertions or [],
        "start_url": c.start_url,
        "tags": c.tags or [],
        "enabled": c.enabled,
        "updated_at": c.updated_at.isoformat() if c.updated_at else None,
    }


def _run(r: Run) -> dict:
    return {
        "id": r.id,
        "project_id": r.project_id,
        "name": r.name,
        "status": r.status,
        "case_ids": r.case_ids or [],
        "concurrency": r.concurrency,
        "total_count": r.total_count,
        "processed_count": r.processed_count,
        "passed_count": r.passed_count,
        "summary": r.summary,
        "started_at": r.started_at.isoformat() if r.started_at else None,
        "finished_at": r.finished_at.isoformat() if r.finished_at else None,
        "created_at": r.created_at.isoformat() if r.created_at else None,
        "created_by": r.created_by,
        "suite_id": r.suite_id,
        "ran_by_user_id": r.ran_by_user_id,
        "trigger": r.trigger,
        "environment_id": r.environment_id,
    }


def _result(x: RunResult) -> dict:
    from app.diagnosis import result_diagnosis
    from app.artifacts import present
    from app.evidence_policy import present as present_modes

    return {
        "id": x.id,
        "run_id": x.run_id,
        "case_id": x.case_id,
        "status": x.status,
        "attempts": x.attempts,
        "flaky": x.flaky,
        "video_url": x.video_url,
        "trace_url": x.trace_url,
        "steps": x.steps or [],
        "diagnostics": x.diagnostics or [],
        "judge_reason": x.judge_reason,
        "verdict": x.verdict,
        "terminal_evidence": x.terminal_evidence,
        "execution_modes": present_modes(x.execution_modes),
        "final_answer": x.final_answer,
        "account_label": x.account_label,
        "latency_ms": x.latency_ms,
        "error": x.error,
        "diagnosis": result_diagnosis(x),
        **present(x),
    }


# ---- projects ----
@router.get("/projects")
async def list_projects(request: Request) -> list[dict]:
    async with db_session() as s:
        q = select(Project).order_by(Project.id.desc())
        # non-admins see only projects they're a member of (unless shared_workspace)
        settings = get_settings()
        user = await auth.current_user(request) if settings.auth_enabled else None
        if user is not None and not user.is_admin and not settings.shared_workspace:
            member_ids = (
                (
                    await s.execute(
                        select(ProjectMember.project_id).where(ProjectMember.user_id == user.id)
                    )
                )
                .scalars()
                .all()
            )
            if not member_ids:
                return []
            q = q.where(Project.id.in_(member_ids))
        rows = (await s.execute(q)).scalars().all()
        out = []
        for p in rows:
            d = _project(p)
            if not d["has_login_state"]:
                d["has_login_state"] = bool(
                    (
                        await s.execute(
                            select(func.count())
                            .select_from(Credential)
                            .where(
                                Credential.project_id == p.id,
                                Credential.is_active == True,
                                Credential.type == "storage_state",
                            )
                        )
                    ).scalar_one()
                )
            d["case_count"] = (
                await s.execute(
                    select(func.count()).select_from(TestCase).where(TestCase.project_id == p.id)
                )
            ).scalar_one()
            last = (
                await s.execute(
                    select(Run).where(Run.project_id == p.id).order_by(Run.id.desc()).limit(1)
                )
            ).scalar_one_or_none()
            d["last_run"] = (
                {
                    "id": last.id,
                    "status": last.status,
                    "pass_rate": (last.summary or {}).get("pass_rate") if last.summary else None,
                    "finished_at": last.finished_at.isoformat() if last.finished_at else None,
                }
                if last
                else None
            )
            out.append(d)
        return out


@router.post("/projects")
async def create_project(body: ProjectIn, request: Request) -> dict:
    async with db_session() as s:
        p = Project(name=body.name, base_url=body.base_url, login_state=body.login_state)
        s.add(p)
        await s.flush()
        # the creator owns the project (so it's visible + manageable under RBAC)
        user = await auth.current_user(request)
        if user is not None:
            s.add(ProjectMember(project_id=p.id, user_id=user.id, role="owner"))
        return _project(p)


@router.put("/projects/{pid}")
async def update_project(pid: int, body: ProjectPatch, request: Request) -> dict:
    await _project_access(request, pid, "owner")
    async with db_session() as s:
        p = await _get_project_or_404(s, pid)
        data = body.model_dump(exclude_none=True)
        if "feishu_bitable_url" in data:
            from app.feishu_bitable import parse_bitable_url

            app_token, table_id = parse_bitable_url(data.pop("feishu_bitable_url"))
            p.feishu_bitable_app_token = app_token
            p.feishu_bitable_table_id = table_id
        for k, v in data.items():
            setattr(p, k, v)
        await s.flush()
        return _project(p)


@router.get("/projects/{pid}/network-policy")
async def get_network_policy(pid: int, request: Request) -> dict:
    role = await _project_access(request, pid, "viewer")
    async with db_session() as s:
        project = await _get_project_or_404(s, pid)
        policy = await load_policy(s, pid)
        urls = [project.base_url, *(await s.scalars(select(Environment.base_url).where(
            Environment.project_id == pid))).all()]
        targets = sorted(set(target for url in urls if url for target in compile_policy(url)["allowed_origins"]))
        return {**policy, "mode": get_settings().browser_network_mode,
                "base_targets": targets, "policy_hash": policy_hash(policy), "can_edit": role == "owner"}


@router.put("/projects/{pid}/network-policy")
async def set_network_policy(pid: int, body: PolicyInput, request: Request) -> dict:
    await _project_access(request, pid, "owner")
    from app.settings_store import set_setting

    async with db_session() as s:
        await _get_project_or_404(s, pid)
        await set_setting(s, f"{KEY_PREFIX}{pid}", body.model_dump_json())
    return await get_network_policy(pid, request)


@router.get("/projects/{pid}/roles")
async def get_roles(pid: int, request: Request) -> dict:
    await _project_access(request, pid, "viewer")
    async with db_session() as s:
        p = await _get_project_or_404(s, pid)
        return {"roles": p.roles or []}


@router.put("/projects/{pid}/roles")
async def set_roles(pid: int, body: RolesIn, request: Request) -> dict:
    await _project_access(request, pid, "editor")
    async with db_session() as s:
        p = await _get_project_or_404(s, pid)
        # keep order, drop blanks/dupes
        seen: list[str] = []
        for r in body.roles:
            r = r.strip()
            if r and r not in seen:
                seen.append(r)
        p.roles = seen
        return {"roles": seen}


def _env(e: Environment) -> dict:
    return {
        "id": e.id,
        "project_id": e.project_id,
        "name": e.name,
        "base_url": e.base_url,
        "is_default": e.is_default,
    }


async def _default_env_id(s, pid: int) -> int | None:
    """The project's default environment. A run without an explicit env must fall back to
    it — base_url and (env, role)->account both live on the environment, so env=None means
    env-bound accounts never match ("角色「x」没有可用账号")."""
    e = (
        (
            await s.execute(
                select(Environment)
                .where(Environment.project_id == pid, Environment.is_default == True)
                .order_by(Environment.id)
            )
        )
        .scalars()
        .first()
    )
    return e.id if e else None


@router.get("/projects/{pid}/environments")
async def list_environments(pid: int, request: Request) -> list[dict]:
    await _project_access(request, pid, "viewer")
    async with db_session() as s:
        await _get_project_or_404(s, pid)
        rows = (
            (
                await s.execute(
                    select(Environment)
                    .where(Environment.project_id == pid)
                    .order_by(Environment.id)
                )
            )
            .scalars()
            .all()
        )
        return [_env(e) for e in rows]


@router.post("/projects/{pid}/environments")
async def create_environment(pid: int, body: EnvironmentIn, request: Request) -> dict:
    await _project_access(request, pid, "editor")
    async with db_session() as s:
        await _get_project_or_404(s, pid)
        if body.is_default:
            for e in (
                (await s.execute(select(Environment).where(Environment.project_id == pid)))
                .scalars()
                .all()
            ):
                e.is_default = False
        e = Environment(
            project_id=pid, name=body.name, base_url=body.base_url, is_default=body.is_default
        )
        s.add(e)
        await s.flush()
        return _env(e)


@router.put("/environments/{eid}")
async def update_environment(eid: int, body: EnvironmentPatch, request: Request) -> dict:
    async with db_session() as s:
        e = await s.get(Environment, eid)
        if e is None:
            raise HTTPException(404, "environment not found")
        await _project_access(request, e.project_id, "editor")
        data = body.model_dump(exclude_none=True)
        if data.get("is_default"):
            for other in (
                (await s.execute(select(Environment).where(Environment.project_id == e.project_id)))
                .scalars()
                .all()
            ):
                other.is_default = False
        for k, v in data.items():
            setattr(e, k, v)
        return _env(e)


@router.delete("/environments/{eid}")
async def delete_environment(eid: int, request: Request) -> dict:
    async with db_session() as s:
        e = await s.get(Environment, eid)
        if e is None:
            raise HTTPException(404, "environment not found")
        await _project_access(request, e.project_id, "editor")
        await s.delete(e)
        return {"deleted": eid}


@router.delete("/projects/{pid}")
async def delete_project(pid: int, request: Request) -> dict:
    """Delete a project and everything under it. Owner-only, irreversible."""
    await _project_access(request, pid, "owner")
    if get_settings().enable_delivery_workflow:
        from app.lifecycle import forbid_purge
        forbid_purge()
    async with db_session() as s:
        p = await _get_project_or_404(s, pid)
        run_ids = (await s.execute(select(Run.id).where(Run.project_id == pid))).scalars().all()
        issue_ids = (
            (await s.execute(select(Issue.id).where(Issue.project_id == pid))).scalars().all()
        )
        if run_ids:
            from app.models import ExecutionTrace

            await s.execute(delete(ExecutionTrace).where(ExecutionTrace.run_id.in_(run_ids)))
            await s.execute(delete(RunAttempt).where(RunAttempt.result_id.in_(
                select(RunResult.id).where(RunResult.run_id.in_(run_ids)))))
            await s.execute(delete(RunResult).where(RunResult.run_id.in_(run_ids)))
        if issue_ids:
            await s.execute(delete(IssueComment).where(IssueComment.issue_id.in_(issue_ids)))
        from app.models import KnowledgeChunk, KnowledgeDocument, KnowledgeQuery, ProjectMemory
        for model in (ProjectMemory, KnowledgeChunk, KnowledgeDocument, KnowledgeQuery, TestCase, Run, Issue, Credential, ProjectMember, TestSuite, Environment):
            await s.execute(delete(model).where(model.project_id == pid))
        from app.models import AppSetting

        await s.execute(delete(AppSetting).where(AppSetting.key == f"{KEY_PREFIX}{pid}"))
        await s.delete(p)
        return {"deleted": pid}


@router.get("/projects/{pid}/gitlab")
async def get_gitlab_config(pid: int, request: Request) -> dict:
    await _project_access(request, pid, "viewer")
    async with db_session() as s:
        p = await _get_project_or_404(s, pid)
        token = (
            (
                await s.execute(
                    select(Credential).where(
                        Credential.project_id == pid,
                        Credential.type == "gitlab_token",
                        Credential.is_active == True,  # noqa: E712
                    )
                )
            )
            .scalars()
            .first()
        )
        has_global = bool(get_settings().gitlab_token)
        source = "project" if token is not None else ("global" if has_global else None)
        return {
            "gitlab_project": p.gitlab_project,
            "has_token": token is not None or has_global,
            "token_source": source,
            "sync_enabled": bool(get_settings().task_broker and get_settings().enable_gitlab),
        }


@router.get("/projects/{pid}/gitlab/projects")
async def list_gitlab_projects(pid: int, request: Request) -> list[dict]:
    """GitLab projects the token can access — populates the settings dropdown. Uses the
    project's token or the server-wide GITLAB_TOKEN; empty list if neither is set."""
    _require_feature(get_settings().enable_gitlab, "GitLab")
    await _project_access(request, pid, "viewer")
    async with db_session() as s:
        await _get_project_or_404(s, pid)
        token = await resolve_token(s, pid)
    if not token:
        return []
    client = GitLabClient(token, project="")
    try:
        items = await client.list_accessible_projects()
    except Exception as e:
        raise HTTPException(502, f"could not list GitLab projects: {e}") from e
    return [
        {"id": p["id"], "path": p["path_with_namespace"], "name": p.get("name")}
        for p in items
        if p.get("path_with_namespace")
    ]


@router.put("/projects/{pid}/gitlab")
async def set_gitlab_config(pid: int, body: GitLabConfigIn, request: Request) -> dict:
    _require_feature(get_settings().enable_gitlab, "GitLab")
    await _project_access(request, pid, "owner")
    """Map this project to a GitLab project and (optionally) store an encrypted token.
    An empty gitlab_project unlinks the project; the token is write-only (never returned)."""
    async with db_session() as s:
        p = await _get_project_or_404(s, pid)
        p.gitlab_project = body.gitlab_project or None
        if body.token:
            if not secret_configured():
                raise HTTPException(
                    400, "TRACECASE_SECRET_KEY not configured — token storage disabled"
                )
            for c in (
                (
                    await s.execute(
                        select(Credential).where(
                            Credential.project_id == pid, Credential.type == "gitlab_token"
                        )
                    )
                )
                .scalars()
                .all()
            ):
                c.is_active = False
            s.add(
                Credential(
                    project_id=pid,
                    type="gitlab_token",
                    label="GitLab token",
                    secret=encrypt(body.token),
                    is_active=True,
                )
            )
        await s.flush()
        project_token = (
            await s.execute(
                select(func.count())
                .select_from(Credential)
                .where(
                    Credential.project_id == pid,
                    Credential.type == "gitlab_token",
                    Credential.is_active == True,  # noqa: E712
                )
            )
        ).scalar_one() > 0
        has_global = bool(get_settings().gitlab_token)
        source = "project" if project_token else ("global" if has_global else None)
        return {
            "gitlab_project": p.gitlab_project,
            "has_token": project_token or has_global,
            "token_source": source,
            "sync_enabled": bool(get_settings().task_broker and get_settings().enable_gitlab),
        }


@router.get("/projects/{pid}/stats")
async def project_stats(pid: int, request: Request) -> dict:
    await _project_access(request, pid, "viewer")
    """Aggregates for the Overview dashboard: counts, pass-rate trend, last-run
    latency/flaky, and the cases that fail most across this project's runs."""
    async with db_session() as s:
        project = await _get_project_or_404(s, pid)

        case_count = (
            await s.execute(
                select(func.count()).select_from(TestCase).where(TestCase.project_id == pid)
            )
        ).scalar_one()
        enabled_count = (
            await s.execute(
                select(func.count())
                .select_from(TestCase)
                .where(TestCase.project_id == pid, TestCase.enabled == True)
            )
        ).scalar_one()

        # Setup-checklist inputs (Overview). The checklist is derived from live state,
        # never from a stored "onboarding done" flag — so it can't drift.
        cred_rows = (
            (await s.execute(select(Credential.healthy).where(Credential.project_id == pid)))
            .scalars()
            .all()
        )
        issue_count = (
            await s.execute(select(func.count()).select_from(Issue).where(Issue.project_id == pid))
        ).scalar_one()

        runs = (
            (await s.execute(select(Run).where(Run.project_id == pid).order_by(Run.id)))
            .scalars()
            .all()
        )
        completed = [r for r in runs if r.status in ("completed", "cancelled") and r.summary]
        trend = [
            {
                "run_id": r.id,
                "name": r.name,
                "pass_rate": (r.summary or {}).get("pass_rate", 0.0),
                "finished_at": r.finished_at.isoformat() if r.finished_at else None,
            }
            for r in completed[-10:]
        ]
        last = runs[-1] if runs else None
        last_summary = (last.summary or {}) if last else {}

        # cases that fail most across all runs in this project
        fail_rows = (
            await s.execute(
                select(RunResult.case_id, func.count().label("n"))
                .join(Run, RunResult.run_id == Run.id)
                .where(Run.project_id == pid, RunResult.status.in_(("failed", "error")))
                .group_by(RunResult.case_id)
                .order_by(func.count().desc())
                .limit(5)
            )
        ).all()
        names = (
            {
                c.id: c.name
                for c in (
                    await s.execute(
                        select(TestCase).where(TestCase.id.in_([r.case_id for r in fail_rows]))
                    )
                ).scalars()
            }
            if fail_rows
            else {}
        )
        top_failing = [
            {"case_id": r.case_id, "name": names.get(r.case_id, f"#{r.case_id}"), "fail_count": r.n}
            for r in fail_rows
        ]

        return {
            "base_url": project.base_url,
            "has_credential": bool(cred_rows),
            "has_healthy_credential": any(cred_rows),
            "issue_count": issue_count,
            "case_count": case_count,
            "enabled_count": enabled_count,
            "run_count": len(runs),
            "last_run": _run(last) if last else None,
            "trend": trend,
            "last_pass_rate": last_summary.get("pass_rate"),
            "last_latency_p50_ms": last_summary.get("latency_p50_ms"),
            "last_flaky": last_summary.get("flaky", 0),
            "top_failing": top_failing,
        }


# ---- test cases ----
async def _get_project_or_404(s, pid: int) -> Project:
    p = await s.get(Project, pid)
    if p is None:
        raise HTTPException(404, "project not found")
    return p


@router.get("/projects/{pid}/testcases")
async def list_cases(pid: int, request: Request) -> list[dict]:
    await _project_access(request, pid, "viewer")
    async with db_session() as s:
        await _get_project_or_404(s, pid)
        rows = (
            (
                await s.execute(
                    select(TestCase).where(TestCase.project_id == pid).order_by(TestCase.id)
                )
            )
            .scalars()
            .all()
        )
        # latest RunResult per case (coverage / pass-rate / compare, and the cases table's
        # "last result" column); one query, newest-first, keep the first row seen per case.
        last: dict[int, LastResult] = {}
        case_ids = [c.id for c in rows]
        if case_ids:
            res_rows = (
                await s.execute(
                    select(
                        RunResult.case_id,
                        RunResult.status,
                        RunResult.run_id,
                        RunResult.created_at,
                    )
                    .where(RunResult.case_id.in_(case_ids))
                    .order_by(RunResult.id.desc())
                )
            ).all()
            for cid, st, run_id, at in res_rows:
                if cid not in last:
                    last[cid] = LastResult(st, run_id, at)
        from app.lifecycle import visible
        return [_case(c, last.get(c.id)) for c in await visible(s, pid, "case", rows)]


async def _next_case_key(s, pid: int) -> str:
    """Readable per-project id like TC-001 (count-based; not uniqueness-enforced)."""
    n = (
        await s.execute(
            select(func.count()).select_from(TestCase).where(TestCase.project_id == pid)
        )
    ).scalar_one()
    return f"TC-{n + 1:03d}"


@router.post("/projects/{pid}/testcases")
async def create_case(pid: int, body: TestCaseIn, request: Request) -> dict:
    await _project_access(request, pid, "editor")
    async with db_session() as s:
        await _get_project_or_404(s, pid)
        data = body.model_dump()
        if not data.get("case_key"):
            data["case_key"] = await _next_case_key(s, pid)
        c = TestCase(project_id=pid, **data)
        s.add(c)
        await s.flush()
        return _case(c)


@router.put("/testcases/{cid}")
async def update_case(cid: int, body: TestCasePatch, request: Request) -> dict:
    async with db_session() as s:
        c = await s.get(TestCase, cid)
        if c is None:
            raise HTTPException(404, "test case not found")
        await _project_access(request, c.project_id, "editor")
        for k, v in body.model_dump(exclude_none=True).items():
            setattr(c, k, v)
        await s.flush()
        return _case(c)


@router.delete("/testcases/{cid}")
async def delete_case(cid: int, request: Request) -> dict:
    from app.models import ExecutionTrace

    async with db_session() as s:
        c = await s.get(TestCase, cid)
        if c is None:
            raise HTTPException(404, "test case not found")
        await _project_access(request, c.project_id, "editor")
        # run_result.case_id is a non-cascading FK — drop the case's historical
        if get_settings().enable_delivery_workflow:
            from app.lifecycle import remove, DeleteInput
            user = await auth.current_user(request)
            row = await remove(s, c.project_id, DeleteInput(kind="case", object_key=str(cid), reason="旧用例删除入口"),
                               f"user:{user.id}" if user else "local:human")
            return {"deleted": cid, "soft_deleted": True, "retention_id": row.id}
        # results first, otherwise the delete violates run_result_case_id_fkey.
        await s.execute(delete(RunAttempt).where(RunAttempt.result_id.in_(
            select(RunResult.id).where(RunResult.case_id == cid))))

        await s.execute(delete(RunResult).where(RunResult.case_id == cid))
        await s.execute(delete(ExecutionTrace).where(ExecutionTrace.case_id == cid))
        await s.delete(c)
        return {"deleted": cid}


def _cred(c: Credential) -> dict:
    # NOTE: never include `secret` — ciphertext must not leave the server.
    return {
        "id": c.id,
        "project_id": c.project_id,
        "type": c.type,
        "role": c.role,
        "environment_id": c.environment_id,
        "label": c.label,
        "username": c.username,
        "is_active": c.is_active,
        "healthy": c.healthy,
        "last_error": c.last_error,
        "last_checked_at": _iso(c.last_checked_at),
        "expires_at": c.expires_at.isoformat() if c.expires_at else None,
        "created_at": c.created_at.isoformat() if c.created_at else None,
    }


@router.get("/projects/{pid}/credentials")
async def list_credentials(pid: int, request: Request) -> list[dict]:
    async with db_session() as s:
        await _get_project_or_404(s, pid)
        await _project_access(request, pid, "viewer")
        rows = (
            (
                await s.execute(
                    select(Credential)
                    # gitlab_token is managed by the GitLab-sync section, not the login list
                    .where(Credential.project_id == pid, Credential.type != "gitlab_token")
                    .order_by(Credential.id.desc())
                )
            )
            .scalars()
            .all()
        )
        return [_cred(c) for c in rows]


@router.post("/projects/{pid}/credentials")
async def create_credential(pid: int, body: CredentialIn, request: Request) -> dict:
    if not secret_configured():
        raise HTTPException(
            400, "TRACECASE_SECRET_KEY not configured — credential storage disabled"
        )
    if body.type == "password" and not body.username:
        raise HTTPException(400, "username is required for a password credential")
    async with db_session() as s:
        await _get_project_or_404(s, pid)
        await _project_access(request, pid, "editor")
        # the default login is a single active storage_state; adding a new one deactivates
        # the previous storage_state only. Role/password accounts coexist (multi-account).
        if body.type == "storage_state":
            existing = (
                (
                    await s.execute(
                        select(Credential).where(
                            Credential.project_id == pid, Credential.type == "storage_state"
                        )
                    )
                )
                .scalars()
                .all()
            )
            for e in existing:
                e.is_active = False
        c = Credential(
            project_id=pid,
            type=body.type,
            role=body.role,
            environment_id=body.environment_id,
            label=body.label or body.type,
            username=body.username,
            secret=encrypt(body.secret),
            is_active=True,
        )
        s.add(c)
        await s.flush()
        return _cred(c)


@router.post("/projects/{pid}/credentials/capture")
async def capture_credential(pid: int, body: CredentialCaptureIn, request: Request) -> dict:
    """Web-only login: server logs into the project's base_url with this account,
    captures the session, and stores it (active) plus the account (for refresh)."""
    if not secret_configured():
        raise HTTPException(
            400, "TRACECASE_SECRET_KEY not configured — credential storage disabled"
        )
    async with db_session() as s:
        project = await _get_project_or_404(s, pid)
        await _project_access(request, pid, "editor")
        base_url = project.base_url
        network_policy = compile_policy(base_url, await load_policy(s, pid))
    if not base_url:
        raise HTTPException(400, "set the project Base URL first")

    from app.executor import capture_session

    try:
        state = await capture_session(base_url, body.username, body.password, network_policy=network_policy)
    except Exception as exc:
        from app.account_leases import AccountLeaseError
        from app.model_quota import ModelQuotaError
        from app.network_policy import NetworkPolicyError

        if isinstance(exc, NetworkPolicyError):
            raise HTTPException(403 if str(exc).endswith("BLOCKED") else 503, str(exc)) from None
        if isinstance(exc, (AccountLeaseError, ModelQuotaError)):
            raise HTTPException(503, str(exc), headers={"Retry-After": "5"}) from None
        raise HTTPException(
            502, f"login capture failed: {type(exc).__name__}: {exc}"[:300]
        ) from exc

    async with db_session() as s:
        existing = (
            (await s.execute(select(Credential).where(Credential.project_id == pid)))
            .scalars()
            .all()
        )
        for e in existing:
            e.is_active = False
        # store the account (inactive, for future refresh) + the captured session (active)
        s.add(
            Credential(
                project_id=pid,
                type="password",
                label=(body.label or "robot account"),
                username=body.username,
                secret=encrypt(body.password),
                is_active=False,
            )
        )
        session_cred = Credential(
            project_id=pid,
            type="storage_state",
            username=body.username,
            label=(body.label or f"{body.username} session"),
            secret=encrypt(state),
            is_active=True,
        )
        s.add(session_cred)
        await s.flush()
        return _cred(session_cred)


@router.post("/credentials/{cid}/activate")
async def activate_credential(cid: int, request: Request) -> dict:
    async with db_session() as s:
        c = await s.get(Credential, cid)
        if c is None:
            raise HTTPException(404, "credential not found")
        await _project_access(request, c.project_id, "editor")
        others = (
            (await s.execute(select(Credential).where(Credential.project_id == c.project_id)))
            .scalars()
            .all()
        )
        for o in others:
            o.is_active = o.id == cid
        return _cred(c)


@router.post("/credentials/{cid}/recheck")
async def recheck_credential(cid: int, request: Request) -> dict:
    """Re-validate a password account by logging into its environment's base URL, and
    update its health. Only password accounts (they carry the login) can be re-checked."""
    async with db_session() as s:
        c = await s.get(Credential, cid)
        if c is None:
            raise HTTPException(404, "credential not found")
        await _project_access(request, c.project_id, "editor")
        if c.type != "password" or not c.username:
            raise HTTPException(400, "only password accounts can be re-checked")
        project = await s.get(Project, c.project_id)
        base_url = project.base_url if project else None
        if c.environment_id is not None:
            env = await s.get(Environment, c.environment_id)
            if env is not None and env.base_url:
                base_url = env.base_url
        username = c.username
        password = decrypt(c.secret)
        network_policy = compile_policy(base_url, await load_policy(s, c.project_id))
    if not base_url:
        raise HTTPException(400, "set the project or environment Base URL first")

    from app.executor import capture_session

    ok = True
    err: str | None = None
    try:
        await capture_session(base_url, username, password, network_policy=network_policy)
    except Exception as exc:
        from app.account_leases import AccountLeaseError
        from app.model_quota import ModelQuotaError
        from app.network_policy import NetworkPolicyError

        if isinstance(exc, NetworkPolicyError):
            raise HTTPException(403 if str(exc).endswith("BLOCKED") else 503, str(exc)) from None
        if isinstance(exc, (AccountLeaseError, ModelQuotaError)):
            raise HTTPException(503, str(exc), headers={"Retry-After": "5"}) from None
        ok = False
        err = f"{type(exc).__name__}: {exc}"[:400]

    async with db_session() as s:
        c = await s.get(Credential, cid)
        if c is None:
            raise HTTPException(404, "credential not found")
        c.healthy = ok
        c.last_error = None if ok else err
        c.last_checked_at = datetime.now(UTC)
        return _cred(c)


@router.delete("/credentials/{cid}")
async def delete_credential(cid: int, request: Request) -> dict:
    async with db_session() as s:
        c = await s.get(Credential, cid)
        if c is None:
            raise HTTPException(404, "credential not found")
        await _project_access(request, c.project_id, "editor")
        await s.delete(c)
        return {"deleted": cid}


@router.get("/testcases/{cid}/results")
async def case_results(cid: int, request: Request) -> list[dict]:
    """This case's outcome across every run it appeared in (newest first)."""
    async with db_session() as s:
        c = await s.get(TestCase, cid)
        if c is None:
            raise HTTPException(404, "test case not found")
        await _project_access(request, c.project_id, "viewer")
        rows = (
            await s.execute(
                select(RunResult, Run)
                .join(Run, RunResult.run_id == Run.id)
                .where(RunResult.case_id == cid)
                .order_by(Run.id.desc())
            )
        ).all()
        return [
            {
                "result_id": rr.id,
                "run_id": run.id,
                "run_name": run.name,
                "status": rr.status,
                "flaky": rr.flaky,
                "latency_ms": rr.latency_ms,
                "judge_reason": rr.judge_reason,
                "video_url": _result(rr)["video_url"],
                "trace_url": _result(rr)["trace_url"],
                "finished_at": run.finished_at.isoformat() if run.finished_at else None,
            }
            for rr, run in rows
        ]


@router.post("/projects/{pid}/testcases/import")
async def import_cases(pid: int, request: Request, file: UploadFile = File(...)) -> dict:
    """Bulk-import test cases from an .xlsx (the only supported format)."""
    data = await file.read()
    try:
        records = excel.parse_workbook(data)
    except Exception as e:
        raise HTTPException(400, f"could not read Excel file: {e}") from e
    async with db_session() as s:
        await _get_project_or_404(s, pid)
        await _project_access(request, pid, "editor")
        imported = 0
        for rec in records:
            try:
                item = TestCaseIn(**rec)
            except Exception:
                continue  # skip malformed rows rather than failing the whole import
            payload = item.model_dump()
            if not payload.get("case_key"):
                payload["case_key"] = await _next_case_key(s, pid)
            s.add(TestCase(project_id=pid, **payload))
            await s.flush()
            imported += 1
    return {"imported": imported}


@router.get("/projects/{pid}/testcases/export")
async def export_cases(pid: int, request: Request) -> StreamingResponse:
    async with db_session() as s:
        await _get_project_or_404(s, pid)
        await _project_access(request, pid, "viewer")
        rows = (
            (
                await s.execute(
                    select(TestCase).where(TestCase.project_id == pid).order_by(TestCase.id)
                )
            )
            .scalars()
            .all()
        )
    content = excel.build_workbook([_case(c) for c in rows])
    return StreamingResponse(
        iter([content]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="project-{pid}-testcases.xlsx"'},
    )


@router.get("/projects/{pid}/testcases/template")
async def testcase_template(pid: int) -> StreamingResponse:
    return StreamingResponse(
        iter([excel.template_bytes()]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="tracecase-testcase-template.xlsx"'},
    )


# ---- runs ----
async def _launch(run_id: int) -> None:
    """Kick off a run: fan its cases out as Celery case-tasks when Redis is configured
    (worker --concurrency is the global budget), else run in-process (dev/no-broker)."""
    if get_settings().enable_reliable_submission or get_settings().enable_fair_scheduler:
        return
    if get_settings().task_broker:
        from app.celery_app import fan_out_run
        from app.engine import prepare_run

        case_ids = await prepare_run(run_id)
        if case_ids:
            fan_out_run(run_id, case_ids)
        return
    task = asyncio.create_task(run_suite(run_id))
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)


@router.post("/projects/{pid}/execution-capabilities")
async def execution_capabilities(pid: int, body: ExecutionPreviewIn,
                                 request: Request) -> dict:
    from app.engine import _effective_prompt, _resolve_login, resolve_start_url
    from app.executor import CaseSpec
    from app.evidence_policy import modes

    await _project_access(request, pid, "editor")
    async with db_session() as session:
        project = await _get_project_or_404(session, pid)
        env_id = body.environment_id or await _default_env_id(session, pid)
        base_url = project.base_url
        if env_id is not None:
            env = await session.get(Environment, env_id)
            if env is None or env.project_id != pid:
                raise HTTPException(404, "environment not found")
            base_url = env.base_url or base_url
        query = select(TestCase).where(TestCase.project_id == pid)
        if body.case_ids:
            query = query.where(TestCase.id.in_(body.case_ids))
        else:
            query = query.where(TestCase.enabled == True)
        cases = (await session.execute(query.order_by(TestCase.id))).scalars().all()
        if body.case_ids and {c.id for c in cases} != set(body.case_ids):
            raise HTTPException(404, "case not found")
        login = await _resolve_login(session, Run(project_id=pid), env_id)
        rows = []
        for case in cases:
            role = bool((case.role or "").strip())
            spec = CaseSpec(case.id, _effective_prompt(case), login_state=login.login_state if not role else None,
                            login_username="role-preview" if role else login.username,
                            login_password=None if role else login.password, expected=case.expected,
                            start_url=resolve_start_url(case.start_url, base_url), assertions=case.assertions or [])
            rows.append({"case_id": case.id, "execution_modes": modes(spec)})
        return {"stage": "preview", "cases": rows}


@router.post("/projects/{pid}/runs")
async def create_run(pid: int, body: RunIn, request: Request) -> dict:
    await _project_access(request, pid, "editor")
    async with db_session() as s:
        from app.outbox import begin_http, record

        submission, replay = await begin_http(s, request, body.model_dump(mode="json", exclude={"memory"} if body.memory is None else None))
        if replay is not None:
            return replay
        proj = await _get_project_or_404(s, pid)
        q = select(TestCase).where(TestCase.project_id == pid, TestCase.enabled == True)
        if body.case_ids:
            q = select(TestCase).where(TestCase.project_id == pid, TestCase.id.in_(body.case_ids))
        cases = (await s.execute(q)).scalars().all()
        if body.tags:
            wanted = set(body.tags)
            cases = [c for c in cases if wanted & set(c.tags or [])]
        if not cases:
            raise HTTPException(400, "no matching test cases")
        # concurrency: explicit request wins, else the project's setting, else default
        concurrency = body.concurrency if body.concurrency != 2 else (proj.run_concurrency or 2)
        run = Run(
            project_id=pid,
            name=body.name,
            case_ids=[c.id for c in cases],
            concurrency=concurrency,
            total_count=len(cases),
            environment_id=body.environment_id or await _default_env_id(s, pid),
        )
        from app.outbox import add_run

        await add_run(s, run)
        run_id = run.id
        if body.memory is not None:
            from app.memory import freeze

            await freeze(s, proj, run, cases[0], body.memory)
        from app.recovery import policy

        await policy(s, run.id, body.recovery_safety)
        from app.scheduler import enqueue

        await enqueue(s, run)
        payload = await record(s, run, _run(run), submission)
    await _launch(run_id)
    return payload


@router.get("/projects/{pid}/runs")
async def list_runs(pid: int, request: Request) -> list[dict]:
    await _project_access(request, pid, "viewer")
    async with db_session() as s:
        rows = (
            (await s.execute(select(Run).where(Run.project_id == pid).order_by(Run.id.desc())))
            .scalars()
            .all()
        )
        from app.lifecycle import visible
        return [_run(r) for r in await visible(s, pid, "run", rows)]


@router.get("/admin/browser-quota")
async def browser_quota_status(request: Request) -> dict:
    await auth.require_admin(request)
    from app.browser_quota import inspect_pool

    return {"enabled": get_settings().enable_browser_quota or get_settings().enable_capacity_management, **await inspect_pool()}


@router.get("/admin/scheduler")
async def scheduler_status(request: Request) -> dict:
    await auth.require_admin(request)
    from app.scheduler import queue_status

    async with db_session() as s:
        return await queue_status(s)


@router.get("/admin/account-leases")
async def account_lease_status(request: Request) -> dict:
    await auth.require_admin(request)
    from app.account_leases import AccountLeaseError, inspect_pools

    try:
        return await inspect_pools()
    except AccountLeaseError as exc:
        raise HTTPException(503, str(exc)) from None


@router.get("/admin/model-quota")
async def model_quota_status(request: Request) -> dict:
    await auth.require_admin(request)
    from app.llm import llm_config
    from app.model_quota import ModelQuotaError, canonical_endpoint, capacity_for, inspect_pools

    try:
        cfg = await llm_config()
        return {**await inspect_pools(), "current_endpoint": canonical_endpoint(cfg.base_url),
                "current_capacity": capacity_for(cfg.base_url)}
    except ModelQuotaError as exc:
        raise HTTPException(503, str(exc)) from None


@router.get("/admin/outbox")
async def outbox_status(request: Request) -> dict:
    await auth.require_admin(request)
    from app.outbox import status

    async with db_session() as s:
        return await status(s)


@router.get("/admin/recovery")
async def recovery_status(request: Request):
    await auth.require_admin(request)
    from app.recovery import status

    async with db_session() as s:
        return await status(s)


@router.get("/runs/{rid}/recovery")
async def run_recovery_status(rid: int, request: Request):
    from app.recovery import status

    async with db_session() as s:
        run = await s.get(Run, rid)
        if run is None:
            raise HTTPException(404, "run not found")
        await _project_access(request, run.project_id, "viewer")
        return await status(s, rid)


@router.post("/admin/recovery/{identity}/decision")
async def recovery_decision(identity: str, body: RecoveryDecision, request: Request):
    await auth.require_admin(request)
    from app.recovery import decide

    user = await auth.current_user(request)
    return await decide(identity, body, user.email if user else "local-admin")


@router.get("/runs/{rid}/delivery")
async def run_delivery_status(rid: int, request: Request) -> dict:
    from app.outbox import status

    async with db_session() as s:
        run = await s.get(Run, rid)
        if run is None:
            raise HTTPException(404, "run not found")
        await _project_access(request, run.project_id, "viewer")
        return await status(s, rid)


@router.get("/runs/{rid}/queue")
async def run_queue_status(rid: int, request: Request) -> dict:
    from app.scheduler import queue_status

    async with db_session() as s:
        run = await s.get(Run, rid)
        if run is None:
            raise HTTPException(404, "run not found")
        await _project_access(request, run.project_id, "viewer")
        return await queue_status(s, rid)


@router.get("/results/{result_id}/attempts")
async def get_result_attempts(result_id: int, request: Request) -> dict:
    from app.attempts import serialize_attempt

    async with db_session() as session:
        result = await session.get(RunResult, result_id)
        run = await session.get(Run, result.run_id) if result is not None else None
        if run is None:
            raise HTTPException(404, "result not found")
        await _project_access(request, run.project_id, "viewer")
        rows = (await session.execute(select(RunAttempt).where(
            RunAttempt.result_id == result_id).order_by(RunAttempt.number))).scalars().all()
        return {"recording_enabled": get_settings().enable_execution_attempts,
                "attempts": [serialize_attempt(row) for row in rows]}


@router.get("/diagnosis/schema")
async def diagnosis_schema() -> dict:
    if not get_settings().enable_diagnostics:
        raise HTTPException(404, "diagnostics disabled")
    from app.diagnosis import Diagnosis

    return Diagnosis.model_json_schema()


@router.get("/runs/{rid}")
async def get_run(rid: int, request: Request) -> dict:
    async with db_session() as s:
        r = await s.get(Run, rid)
        if r is None:
            raise HTTPException(404, "run not found")
        await _project_access(request, r.project_id, "viewer")
        from app.diagnosis import diagnosis_summary

        results = (await s.execute(select(RunResult).where(RunResult.run_id == rid))).scalars().all()
        return {**_run(r), "ran_by_label": await _user_label(s, r.ran_by_user_id),
                "memory": {"case_id": r.memory_case_id, "selected": r.memory_selected, "applied": r.memory_applied,
                           "checks": r.memory_checks or []} if r.memory_case_id is not None else None,
                "diagnosis_summary": diagnosis_summary(results)}


@router.get("/runs/{rid}/results")
async def get_results(rid: int, request: Request) -> list[dict]:
    async with db_session() as s:
        run = await s.get(Run, rid)
        if run is None:
            raise HTTPException(404, "run not found")
        await _project_access(request, run.project_id, "viewer")
        rows = (
            (
                await s.execute(
                    select(RunResult).where(RunResult.run_id == rid).order_by(RunResult.id)
                )
            )
            .scalars()
            .all()
        )
        return [_result(x) for x in rows]


@router.post("/runs/{rid}/cancel")
async def cancel_run(rid: int, request: Request) -> dict:
    async with db_session() as s:
        r = await s.get(Run, rid)
        if r is None:
            raise HTTPException(404, "run not found")
        await _project_access(request, r.project_id, "editor")
        if get_settings().enable_cancel_propagation:
            from app.cancellation import request as request_cancel

            user = await auth.current_user(request)
            await request_cancel(s, r, user.email if user else "local-user")
        elif r.status in ("pending", "running"):
            r.status = "cancelled"
        return _run(r)


@router.get("/runs/{rid}/cancellation")
async def run_cancellation_status(rid: int, request: Request):
    from app.cancellation import status

    async with db_session() as s:
        run = await s.get(Run, rid)
        if run is None:
            raise HTTPException(404, "run not found")
        await _project_access(request, run.project_id, "viewer")
        return await status(s, rid)


@router.get("/admin/cancellation")
async def cancellation_status(request: Request):
    await auth.require_admin(request)
    from app.cancellation import status

    async with db_session() as s:
        return await status(s)


@router.get("/runs/{rid}/telemetry")
async def execution_telemetry(rid: int, request: Request):
    from app.telemetry import run_status

    async with db_session() as s:
        run = await s.get(Run, rid)
        if run is None:
            raise HTTPException(404, "run not found")
        await _project_access(request, run.project_id, "viewer")
        return await run_status(s, run)


@router.get("/admin/observability")
async def execution_overview(request: Request):
    await auth.require_admin(request)
    from app.telemetry import overview

    async with db_session() as s:
        return await overview(s)


@router.get("/admin/metrics")
async def execution_metrics(request: Request):
    await auth.require_admin(request)
    from fastapi.responses import Response
    from app.telemetry import overview, prometheus

    async with db_session() as s:
        return Response(prometheus(await overview(s)), media_type="text/plain; version=0.0.4")


@router.post("/admin/cancellation/{identity}/resolve")
async def resolve_cancellation(identity: str, body: CancellationResolution, request: Request):
    await auth.require_admin(request)
    from app.cancellation import resolve

    user = await auth.current_user(request)
    return await resolve(identity, body, user.email if user else "local-admin")


# strip any stack of re-run prefixes so names don't nest ("re-run of re-run of …")
_RERUN_PREFIX = re.compile(r"^(re-run of ((failures|errors) in )?)+")

# Which of the previous run's cases to take, keyed on their verdict. A case with no result
# row at all counts as an error — no verdict is an infra outcome, not a product one.
_RERUN_SETS = {
    "failing": lambda st: st != "passed",  # judge failures AND infra errors
    "error": lambda st: st == "error",  # infra errors + timeouts only
}
_RERUN_NAMES = {"failing": "failures", "error": "errors"}


@router.post("/runs/{rid}/rerun")
async def rerun(
    rid: int, request: Request, only: str | None = None, failed_only: bool = False
) -> dict:
    """Re-run an existing run's cases. `only` narrows the set:

    - unset: every case, exactly as before.
    - failing: everything that did not pass. After fixing something you want the verdict on
      what was broken, not another hour re-proving what passed (49 cases ≈ 2h, its failures
      ≈ 30min).
    - error: only the infra outcomes — timeouts, dead sessions, crashed browsers. A judge
      'failed' is a finding about the product and re-running it proves nothing; an 'error'
      means the tool never got a verdict, so it is the one worth another attempt.
    """
    if failed_only and only is None:  # accept the older SPA's parameter
        only = "failing"
    if only is not None and only not in _RERUN_SETS:
        raise HTTPException(400, f"unknown re-run set {only!r}")
    async with db_session() as s:
        old = await s.get(Run, rid)
        if old is None:
            raise HTTPException(404, "run not found")
        await _project_access(request, old.project_id, "editor")
        from app.outbox import begin_http, record

        submission, replay = await begin_http(s, request, {"only": only, "failed_only": failed_only})
        if replay is not None:
            return replay
        case_ids = list(old.case_ids or [])
        base = _RERUN_PREFIX.sub("", old.name)
        name = f"re-run of {base}"
        if only is not None:
            rows = (
                (await s.execute(select(RunResult).where(RunResult.run_id == rid))).scalars().all()
            )
            verdict = {r.case_id: r.status for r in rows}
            keep = _RERUN_SETS[only]
            case_ids = [c for c in case_ids if keep(verdict.get(c, "error"))]
            if not case_ids:
                raise HTTPException(400, f"this run has no {only} cases to re-run")
            name = f"re-run of {_RERUN_NAMES[only]} in {base}"
        # the project's current 并发数 wins over whatever the original run was created
        # with — otherwise raising it in settings silently does nothing for re-runs, which
        # is exactly when you are trying to make a two-hour run shorter.
        project = await s.get(Project, old.project_id)
        new = Run(
            project_id=old.project_id,
            name=name,
            case_ids=case_ids,
            concurrency=(project.run_concurrency if project else None) or old.concurrency,
            total_count=len(case_ids),
            environment_id=old.environment_id or await _default_env_id(s, old.project_id),
        )
        from app.outbox import add_run

        await add_run(s, new)
        new_id = new.id
        from app.recovery import policy

        await policy(s, new.id)
        from app.scheduler import enqueue

        await enqueue(s, new)
        payload = await record(s, new, _run(new), submission)
    await _launch(new_id)
    return payload


@router.patch("/runs/{rid}")
async def update_run(rid: int, body: RunPatch, request: Request) -> dict:
    """Rename a run."""
    async with db_session() as s:
        r = await s.get(Run, rid)
        if r is None:
            raise HTTPException(404, "run not found")
        await _project_access(request, r.project_id, "editor")
        r.name = body.name
        return _run(r)


@router.delete("/runs/{rid}")
async def delete_run(rid: int, request: Request) -> dict:
    """Delete a run and its results. A running run is cancelled first."""
    async with db_session() as s:
        r = await s.get(Run, rid)
        if r is None:
            raise HTTPException(404, "run not found")
        await _project_access(request, r.project_id, "editor")
        if get_settings().enable_delivery_workflow:
            from app.lifecycle import remove, DeleteInput
            user = await auth.current_user(request)
            row = await remove(s, r.project_id, DeleteInput(kind="run", object_key=str(rid), reason="旧运行删除入口"),
                               f"user:{user.id}" if user else "local:human")
            return {"deleted": rid, "soft_deleted": True, "retention_id": row.id}
        from app.models import ExecutionTrace

        await s.execute(delete(ExecutionTrace).where(ExecutionTrace.run_id == rid))
        await s.execute(delete(RunAttempt).where(RunAttempt.result_id.in_(
            select(RunResult.id).where(RunResult.run_id == rid))))
        await s.execute(delete(RunResult).where(RunResult.run_id == rid))
        await s.delete(r)
    return {"deleted": rid}


@router.get("/runs/{rid}/export")
async def export_run(rid: int, request: Request) -> Response:
    """Download a run's per-case results as CSV (case metadata joined in)."""
    async with db_session() as s:
        run = await s.get(Run, rid)
        if run is None:
            raise HTTPException(404, "run not found")
        await _project_access(request, run.project_id, "viewer")
        results = (
            (
                await s.execute(
                    select(RunResult).where(RunResult.run_id == rid).order_by(RunResult.id)
                )
            )
            .scalars()
            .all()
        )
        cases = (
            (await s.execute(select(TestCase).where(TestCase.id.in_([x.case_id for x in results]))))
            .scalars()
            .all()
        )
    by_case = {c.id: c for c in cases}
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "case_key",
            "name",
            "module",
            "priority",
            "status",
            "attempts",
            "flaky",
            "latency_ms",
            "judge_reason",
        ]
    )
    for x in results:
        c = by_case.get(x.case_id)
        writer.writerow(
            [
                (c.case_key if c else "") or f"#{x.case_id}",
                c.name if c else "",
                (c.module if c else "") or "",
                c.priority if c else "",
                x.status,
                x.attempts,
                "yes" if x.flaky else "",
                x.latency_ms,
                (x.judge_reason or x.error or "").replace("\n", " "),
            ]
        )
    filename = f"run-{rid}-results.csv"
    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/runs/{rid}/stream")
async def stream_run(rid: int, request: Request) -> EventSourceResponse:
    async with db_session() as s:
        r0 = await s.get(Run, rid)
        if r0 is None:
            raise HTTPException(404, "run not found")
        await _project_access(request, r0.project_id, "viewer")

    async def gen() -> Any:
        while True:
            async with db_session() as s:
                r = await s.get(Run, rid)
            if r is None:
                yield {"event": "error", "data": "run not found"}
                return
            import json

            yield {"event": "progress", "data": json.dumps(_run(r))}
            if r.status in ("completed", "failed", "cancelled"):
                return
            await asyncio.sleep(1.0)

    return EventSourceResponse(gen())


# ---- issues (Kanban) ----
# ---- test suites ----
async def _user_label(s, uid: int | None) -> str | None:
    if uid is None:
        return None
    u = await s.get(User, uid)
    return (u.name or u.email) if u else None


async def _suite(s, x: TestSuite) -> dict:
    return {
        "id": x.id,
        "project_id": x.project_id,
        "name": x.name,
        "description": x.description,
        "selection_mode": x.selection_mode,
        "case_ids": x.case_ids or [],
        "tag_filter": x.tag_filter or [],
        "owner_user_id": x.owner_user_id,
        "owner_label": await _user_label(s, x.owner_user_id),
        "runner_user_id": x.runner_user_id,
        "runner_label": await _user_label(s, x.runner_user_id),
        "environment_id": x.environment_id,
        "cadence": x.cadence,
        "due_at": _iso(x.due_at),
        "last_run_id": x.last_run_id,
        "last_status": x.last_status,
        "last_run_at": _iso(x.last_run_at),
        "created_at": _iso(x.created_at),
    }


async def _resolve_suite_case_ids(s, x: TestSuite) -> list[int]:
    """Concrete, still-existing case ids for a suite (tag filter resolved live)."""
    if x.selection_mode == "tags" and x.tag_filter:
        wanted = set(x.tag_filter)
        rows = (
            (
                await s.execute(
                    select(TestCase).where(
                        TestCase.project_id == x.project_id, TestCase.enabled == True
                    )
                )
            )
            .scalars()
            .all()
        )
        return [c.id for c in rows if wanted & set(c.tags or [])]
    ids = x.case_ids or []
    if not ids:
        return []
    keep = set(
        (
            await s.execute(
                select(TestCase.id).where(TestCase.id.in_(ids), TestCase.project_id == x.project_id)
            )
        )
        .scalars()
        .all()
    )
    return [i for i in ids if i in keep]


@router.get("/projects/{pid}/suites")
async def list_suites(pid: int, request: Request) -> list[dict]:
    await _project_access(request, pid, "viewer")
    async with db_session() as s:
        await _get_project_or_404(s, pid)
        rows = (
            (
                await s.execute(
                    select(TestSuite)
                    .where(TestSuite.project_id == pid)
                    .order_by(TestSuite.id.desc())
                )
            )
            .scalars()
            .all()
        )
        return [await _suite(s, x) for x in rows]


@router.post("/projects/{pid}/suites")
async def create_suite(pid: int, body: SuiteIn, request: Request) -> dict:
    await _project_access(request, pid, "editor")
    async with db_session() as s:
        await _get_project_or_404(s, pid)
        user = await auth.current_user(request)
        x = TestSuite(
            project_id=pid,
            **body.model_dump(),
            due_at=_next_due(body.cadence),
            created_by=user.email if user else None,
        )
        s.add(x)
        await s.flush()
        if x.runner_user_id is not None:
            await notify.push(
                s,
                user_id=x.runner_user_id,
                type="assigned",
                title=f"你被指派为套件执行人:{x.name}",
                body="请按约定周期运行该测试套件并复核结果。",
                link=f"/projects/{pid}/suites",
                suite_id=x.id,
            )
        return await _suite(s, x)


@router.get("/suites/{sid}")
async def get_suite(sid: int, request: Request) -> dict:
    async with db_session() as s:
        x = await s.get(TestSuite, sid)
        if x is None:
            raise HTTPException(404, "suite not found")
        await _project_access(request, x.project_id, "viewer")
        return await _suite(s, x)


@router.put("/suites/{sid}")
async def update_suite(sid: int, body: SuitePatch, request: Request) -> dict:
    async with db_session() as s:
        x = await s.get(TestSuite, sid)
        if x is None:
            raise HTTPException(404, "suite not found")
        await _project_access(request, x.project_id, "editor")
        prev_runner = x.runner_user_id
        data = body.model_dump(exclude_none=True)
        for k, v in data.items():
            setattr(x, k, v)
        if "cadence" in data:  # recompute next due from the new cadence
            x.due_at = _next_due(x.cadence, x.last_run_at)
        await s.flush()
        if x.runner_user_id is not None and x.runner_user_id != prev_runner:
            await notify.push(
                s,
                user_id=x.runner_user_id,
                type="assigned",
                title=f"你被指派为套件执行人:{x.name}",
                body="请按约定周期运行该测试套件并复核结果。",
                link=f"/projects/{x.project_id}/suites",
                suite_id=x.id,
            )
        return await _suite(s, x)


@router.post("/suites/{sid}/assign")
async def assign_suite(sid: int, body: SuiteAssignIn, request: Request) -> dict:
    async with db_session() as s:
        x = await s.get(TestSuite, sid)
        if x is None:
            raise HTTPException(404, "suite not found")
        await _project_access(request, x.project_id, "editor")
        changed = x.runner_user_id != body.runner_user_id
        x.runner_user_id = body.runner_user_id
        await s.flush()
        if changed and x.runner_user_id is not None:
            await notify.push(
                s,
                user_id=x.runner_user_id,
                type="assigned",
                title=f"你被指派为套件执行人:{x.name}",
                body="请按约定周期运行该测试套件并复核结果。",
                link=f"/projects/{x.project_id}/suites",
                suite_id=x.id,
            )
        return await _suite(s, x)


@router.delete("/suites/{sid}")
async def delete_suite(sid: int, request: Request) -> dict:
    async with db_session() as s:
        x = await s.get(TestSuite, sid)
        if x is None:
            raise HTTPException(404, "suite not found")
        await _project_access(request, x.project_id, "editor")
        await s.delete(x)
        return {"deleted": sid}


@router.post("/suites/{sid}/run")
async def run_suite_now(sid: int, request: Request) -> dict:
    """Any project member may run a suite; the Run records who actually ran it."""
    async with db_session() as s:
        x = await s.get(TestSuite, sid)
        if x is None:
            raise HTTPException(404, "suite not found")
        await _project_access(request, x.project_id, "viewer")
        from app.outbox import begin_http, record

        submission, replay = await begin_http(s, request, {})
        if replay is not None:
            return replay
        user = await auth.current_user(request)
        project = await s.get(Project, x.project_id)
        case_ids = await _resolve_suite_case_ids(s, x)
        if not case_ids:
            raise HTTPException(400, "suite has no runnable cases")
        run = Run(
            project_id=x.project_id,
            name=x.name,
            case_ids=case_ids,
            concurrency=(project.run_concurrency if project else None) or 2,
            total_count=len(case_ids),
            suite_id=x.id,
            ran_by_user_id=user.id if user else None,
            trigger="suite",
            environment_id=x.environment_id or await _default_env_id(s, x.project_id),
            created_by=user.email if user else None,
        )
        from app.outbox import add_run

        await add_run(s, run)
        run_id = run.id
        from app.scheduler import enqueue

        from app.recovery import policy

        await policy(s, run.id)

        await enqueue(s, run)
        payload = await record(s, run, _run(run), submission)
    await _launch(run_id)
    return payload


# ---- notifications (per current user) ----
def _notif(n: Notification) -> dict:
    return {
        "id": n.id,
        "type": n.type,
        "title": n.title,
        "body": n.body,
        "link": n.link,
        "suite_id": n.suite_id,
        "run_id": n.run_id,
        "issue_id": n.issue_id,
        "read": n.read_at is not None,
        "created_at": _iso(n.created_at),
    }


@router.get("/notifications")
async def list_notifications(request: Request) -> list[dict]:
    user = await auth.current_user(request)
    if user is None:
        return []
    async with db_session() as s:
        rows = (
            (
                await s.execute(
                    select(Notification)
                    .where(Notification.user_id == user.id)
                    .order_by(Notification.read_at.isnot(None), Notification.created_at.desc())
                    .limit(50)
                )
            )
            .scalars()
            .all()
        )
        return [_notif(n) for n in rows]


@router.get("/notifications/unread-count")
async def unread_count(request: Request) -> dict:
    user = await auth.current_user(request)
    if user is None:
        return {"count": 0}
    async with db_session() as s:
        n = (
            await s.execute(
                select(func.count())
                .select_from(Notification)
                .where(Notification.user_id == user.id, Notification.read_at.is_(None))
            )
        ).scalar_one()
        return {"count": n}


@router.post("/notifications/{nid}/read")
async def read_notification(nid: int, request: Request) -> dict:
    user = await auth.current_user(request)
    async with db_session() as s:
        n = await s.get(Notification, nid)
        if n is None or (user is not None and n.user_id != user.id):
            raise HTTPException(404, "notification not found")
        if n.read_at is None:
            n.read_at = datetime.now(UTC)
        return {"ok": True}


@router.post("/notifications/read-all")
async def read_all_notifications(request: Request) -> dict:
    user = await auth.current_user(request)
    if user is None:
        return {"ok": True}
    async with db_session() as s:
        rows = (
            (
                await s.execute(
                    select(Notification).where(
                        Notification.user_id == user.id, Notification.read_at.is_(None)
                    )
                )
            )
            .scalars()
            .all()
        )
        now = datetime.now(UTC)
        for n in rows:
            n.read_at = now
        return {"ok": True, "marked": len(rows)}


def _issue(i: Issue) -> dict:
    return {
        "id": i.id,
        "project_id": i.project_id,
        "title": i.title,
        "description": i.description,
        "status": i.status,
        "severity": i.severity,
        "assignee": i.assignee,
        "assignee_user_id": i.assignee_user_id,
        "labels": i.labels or [],
        "case_id": i.case_id,
        "run_id": i.run_id,
        "result_id": i.result_id,
        "gitlab_iid": i.gitlab_iid,
        "gitlab_url": _gitlab_web_url(i.gitlab_project, i.gitlab_iid),
        "created_at": i.created_at.isoformat() if i.created_at else None,
        "updated_at": i.updated_at.isoformat() if i.updated_at else None,
    }


def _comment(c: IssueComment) -> dict:
    return {
        "id": c.id,
        "issue_id": c.issue_id,
        "body": c.body,
        "author": c.author,
        "created_at": c.created_at.isoformat() if c.created_at else None,
    }


@router.get("/projects/{pid}/issues")
async def list_issues(pid: int, request: Request, status: str | None = None) -> list[dict]:
    await _project_access(request, pid, "viewer")
    async with db_session() as s:
        await _get_project_or_404(s, pid)
        q = select(Issue).where(Issue.project_id == pid).order_by(Issue.id.desc())
        if status:
            q = q.where(Issue.status == status)
        return [_issue(i) for i in (await s.execute(q)).scalars().all()]


@router.post("/projects/{pid}/issues")
async def create_issue(pid: int, body: IssueIn, request: Request) -> dict:
    await _project_access(request, pid, "editor")
    async with db_session() as s:
        await _get_project_or_404(s, pid)
        i = Issue(project_id=pid, **body.model_dump())
        s.add(i)
        await s.flush()
        if i.assignee_user_id is not None:
            await notify.push(
                s,
                user_id=i.assignee_user_id,
                type="issue_assigned",
                title=f"你被指派了问题:{i.title}",
                body=f"严重度 {i.severity}。",
                link=f"/projects/{pid}/issues",
                issue_id=i.id,
            )
        enqueue_push(i.id)  # auto-push every new issue (no-ops if project has no GitLab config)
        issue_id = i.id
        payload = _issue(i)
    await feishu_notify.mirror_issue(issue_id)  # mirror to the project's Bitable (best-effort)
    return payload


@router.get("/issues/{iid}")
async def get_issue(iid: int, request: Request) -> dict:
    async with db_session() as s:
        i = await s.get(Issue, iid)
        if i is None:
            raise HTTPException(404, "issue not found")
        await _project_access(request, i.project_id, "viewer")
        comments = (
            (
                await s.execute(
                    select(IssueComment)
                    .where(IssueComment.issue_id == iid)
                    .order_by(IssueComment.id)
                )
            )
            .scalars()
            .all()
        )
        return {**_issue(i), "comments": [_comment(c) for c in comments]}


@router.put("/issues/{iid}")
async def update_issue(iid: int, body: IssuePatch, request: Request) -> dict:
    async with db_session() as s:
        i = await s.get(Issue, iid)
        if i is None:
            raise HTTPException(404, "issue not found")
        await _project_access(request, i.project_id, "editor")
        prev_assignee = i.assignee_user_id
        prev_status = i.status
        if i.defect_revision is not None and body.status is not None and body.status != i.status:
            raise HTTPException(409, "DELIVERY_DEFECT_TRANSITION_REQUIRED")
        for k, v in body.model_dump(exclude_none=True).items():
            setattr(i, k, v)
        await s.flush()
        status_changed = i.status != prev_status
        if i.assignee_user_id is not None and i.assignee_user_id != prev_assignee:
            await notify.push(
                s,
                user_id=i.assignee_user_id,
                type="issue_assigned",
                title=f"你被指派了问题:{i.title}",
                body=f"严重度 {i.severity},当前状态 {i.status}。",
                link=f"/projects/{i.project_id}/issues",
                issue_id=i.id,
            )
        enqueue_push(i.id)  # mirror status/field edits up to GitLab
        issue_id = i.id
        payload = _issue(i)
    if status_changed:
        await feishu_notify.push_issue_update(issue_id)  # best-effort push to bound chat
        await feishu_notify.sync_issue_to_bitable(issue_id)  # write status back to Bitable
    return payload


@router.delete("/issues/{iid}")
async def delete_issue(iid: int, request: Request) -> dict:
    async with db_session() as s:
        i = await s.get(Issue, iid)
        if i is None:
            raise HTTPException(404, "issue not found")
        await _project_access(request, i.project_id, "editor")
        if i.defect_revision is not None:
            raise HTTPException(409, "PROTECTED_DELIVERY_HISTORY")
        await s.delete(i)
        return {"deleted": iid}


@router.post("/issues/{iid}/comments")
async def add_comment(iid: int, body: IssueCommentIn, request: Request) -> dict:
    async with db_session() as s:
        i = await s.get(Issue, iid)
        if i is None:
            raise HTTPException(404, "issue not found")
        await _project_access(request, i.project_id, "editor")
        c = IssueComment(issue_id=iid, body=body.body, author=body.author)
        s.add(c)
        await s.flush()
        enqueue_push(iid)  # push mirrors unsynced comments up as GitLab notes
        return _comment(c)


# ---- feishu feedback bot ----
def _feedback(f: FeedbackItem) -> dict:
    return {
        "id": f.id,
        "source": f.source,
        "chat_id": f.chat_id,
        "chat_type": f.chat_type,
        "sender_id": f.sender_id,
        "sender_name": f.sender_name,
        "content": f.content,
        "title": f.title,
        "category": f.category,
        "severity": f.severity,
        "answer": f.answer,
        "answered": f.answered,
        "status": f.status,
        "project_id": f.project_id,
        "issue_id": f.issue_id,
        "created_at": f.created_at.isoformat() if f.created_at else None,
    }


@public.post("/feishu/events")
async def feishu_events(request: Request) -> dict:
    """Feishu event subscription callback (Feishu posts here; no user auth).

    Handles the url_verification handshake and dispatches message events to a
    background worker, returning 200 immediately so Feishu doesn't retry (3s).
    """
    _require_feature(get_settings().enable_feishu, "Feishu")
    body = await request.json()
    if "encrypt" in body:
        # Leave "Encrypt Key" blank in the Feishu console — decryption unsupported.
        raise HTTPException(400, "encrypted events not supported; clear the Encrypt Key")
    async with db_session() as s:
        token = (await feishu.resolve_config(s))["verification_token"]
    if body.get("type") == "url_verification":
        if token and body.get("token") != token:
            raise HTTPException(403, "bad verification token")
        return {"challenge": body.get("challenge")}
    header = body.get("header") or {}
    if token and header.get("token") != token:
        raise HTTPException(403, "bad verification token")
    if header.get("event_type") == "im.message.receive_v1":
        feishu.schedule(body)
    return {"code": 0}


@router.get("/projects/{pid}/feedback")
async def list_project_feedback(
    pid: int,
    request: Request,
    status: str | None = None,
    category: str | None = None,
    limit: int = 100,
) -> list[dict]:
    """Feishu-collected feedback for one project, newest first."""
    await _project_access(request, pid, "viewer")
    async with db_session() as s:
        q = (
            select(FeedbackItem)
            .where(FeedbackItem.project_id == pid)
            .order_by(FeedbackItem.id.desc())
        )
        if status:
            q = q.where(FeedbackItem.status == status)
        if category:
            q = q.where(FeedbackItem.category == category)
        q = q.limit(min(max(limit, 1), 200))
        return [_feedback(f) for f in (await s.execute(q)).scalars().all()]


@router.post("/feedback/{fid}/promote")
async def promote_feedback(fid: int, request: Request) -> dict:
    """Convert a feedback item into an Issue on its project's board (idempotent)."""
    async with db_session() as s:
        f = await s.get(FeedbackItem, fid)
        if f is None:
            raise HTTPException(404, "feedback not found")
        if f.project_id is None:
            raise HTTPException(400, "feedback has no project — bind the chat first")
        await _project_access(request, f.project_id, "editor")
        if f.issue_id is not None:
            existing = await s.get(Issue, f.issue_id)
            if existing is not None:
                return _issue(existing)
        i = Issue(
            project_id=f.project_id,
            title=f.title or f.content[:60],
            description=f.content,
            severity=f.severity,
            labels=["feishu"],
            created_by=f.sender_id,
        )
        s.add(i)
        await s.flush()
        f.issue_id = i.id
        issue_id = i.id
        payload = _issue(i)
    enqueue_push(issue_id)
    await feishu_notify.mirror_issue(issue_id)
    return payload


# ---- artifacts ----
@router.api_route("/results/{rid}/terminal-screenshot", methods=["GET", "HEAD"])
async def result_terminal_screenshot(rid: int, request: Request):
    return await _serve_artifact(rid, "terminal_screenshot", request)


@router.api_route("/attempts/{aid}/terminal-screenshot", methods=["GET", "HEAD"])
async def attempt_terminal_screenshot(aid: int, request: Request):
    return await _serve_artifact(aid, "terminal_screenshot", request, is_attempt=True)


@router.api_route("/results/{rid}/video", methods=["GET", "HEAD"])
async def result_video(rid: int, request: Request):
    return await _redirect_artifact(rid, "video_url", request)


@router.api_route("/results/{rid}/trace", methods=["GET", "HEAD"])
async def result_trace(rid: int, request: Request):
    return await _redirect_artifact(rid, "trace_url", request)


async def _redirect_artifact(rid: int, field: str, request: Request):
    return await _serve_artifact(rid, field.removesuffix("_url"), request)


async def _serve_artifact(identity, kind, request, *, is_attempt=False, index=None):
    from app.artifacts import authorized_row, deliver, selected_reference

    async with db_session() as s:
        row, result_id = await authorized_row(s, request, identity, is_attempt=is_attempt)
        ref = selected_reference(row, result_id, kind, index)
    return await deliver(ref, request)


@router.api_route("/results/{rid}/screenshots/{index}", methods=["GET", "HEAD"])
async def result_screenshot(rid: int, index: int, request: Request):
    return await _serve_artifact(rid, "screenshot", request, index=index)


@router.api_route("/attempts/{aid}/video", methods=["GET", "HEAD"])
async def attempt_video(aid: int, request: Request):
    return await _serve_artifact(aid, "video", request, is_attempt=True)


@router.api_route("/attempts/{aid}/trace", methods=["GET", "HEAD"])
async def attempt_trace(aid: int, request: Request):
    return await _serve_artifact(aid, "trace", request, is_attempt=True)


@router.api_route("/attempts/{aid}/screenshots/{index}", methods=["GET", "HEAD"])
async def attempt_screenshot(aid: int, index: int, request: Request):
    return await _serve_artifact(aid, "screenshot", request, is_attempt=True, index=index)


@artifact_router.api_route("/artifacts/{key:path}", methods=["GET", "HEAD"])
async def legacy_artifact(key: str, request: Request):
    from app.artifacts import deliver, legacy_reference

    async with db_session() as s:
        ref = await legacy_reference(s, key, request)
    return await deliver(ref, request)
