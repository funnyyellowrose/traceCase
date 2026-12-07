"""FastAPI app factory."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

from app.api import public as public_router
from app.api import router
from app.api import artifact_router
from app.config import get_settings
from app.db import init_db
from app.deployment import cors_origins


async def _seed_admin() -> None:
    """Create the first admin from ADMIN_EMAIL/ADMIN_PASSWORD when no users exist."""
    from sqlalchemy import func, select

    from app import auth
    from app.db import db_session
    from app.models import User

    s = get_settings()
    if not (s.admin_email and s.admin_password):
        return
    async with db_session() as sess:
        count = (await sess.execute(select(func.count()).select_from(User))).scalar_one()
        if count:
            return
        sess.add(
            User(
                email=s.admin_email.strip().lower(),
                name="Admin",
                password_hash=auth.hash_password(s.admin_password),
                is_admin=True,
                is_active=True,
            )
        )


async def _fail_orphaned_runs() -> None:
    """In-process runs die with the process, so any left 'pending'/'running' at boot are
    dead — mark them failed (per-case results already persisted). Skipped when Redis is
    configured: there Celery owns durability and queued case tasks survive a restart."""
    from datetime import UTC, datetime

    from sqlalchemy import select, update

    from app.db import db_session
    from app.models import RecoveryExecution, RecoveryPolicy, Run, RunResult, RunSubmission, ScheduledCase

    if get_settings().task_broker:
        return
    async with db_session() as s:
        from app.attempts import interrupt_attempts

        orphan_ids = select(RunResult.id).join(Run, RunResult.run_id == Run.id).where(
            Run.status.in_(("pending", "running")),
            Run.id.not_in(select(RecoveryExecution.run_id)),
            Run.id.not_in(select(RecoveryPolicy.run_id)),
            Run.id.not_in(select(RunSubmission.run_id).where(RunSubmission.run_id.is_not(None))),
            Run.id.not_in(select(ScheduledCase.run_id)))
        await interrupt_attempts(s, orphan_ids, "local_process_restarted")
        await s.execute(
            update(Run)
            .where(Run.status.in_(("pending", "running")))
            .where(Run.id.not_in(select(RecoveryExecution.run_id)))
            .where(Run.id.not_in(select(RecoveryPolicy.run_id)))
            .where(Run.id.not_in(select(ScheduledCase.run_id)))
            .where(Run.id.not_in(select(RunSubmission.run_id).where(RunSubmission.run_id.is_not(None))))
            .values(status="failed", finished_at=datetime.now(UTC))
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    if get_settings().local_review_only or get_settings().local_workflow_only:
        await _seed_admin()
        publisher = None
        if get_settings().enable_delivery_queue:
            from app.workflow_queue import Publisher
            publisher = Publisher()
            await publisher.start()
        try:
            yield
        finally:
            if publisher:
                await publisher.stop()
        return
    from app.capacity import validate_startup as validate_capacity

    await validate_capacity()
    if get_settings().enable_capacity_management and not get_settings().enable_execution_process:
        # Cold browser-use imports can block the loop while other cases renew leases.
        import importlib

        for module in ("browser_use.agent.service", "browser_use.browser", "browser_use.llm.openai.chat"):
            importlib.import_module(module)
    from app.account_leases import validate_startup

    await validate_startup()
    from app.model_quota import validate_startup as validate_model_quota

    await validate_model_quota()
    await _seed_admin()
    from sqlalchemy import select

    from app.db import db_session
    from app.models import ScheduledCase
    from app.scheduler import LIVE, Scheduler
    from app.outbox import Relay
    from app.recovery import Monitor
    from app.cancellation import Monitor as CancellationMonitor

    scheduler = Scheduler()
    relay = Relay()
    recovery = Monitor()
    cancellation = CancellationMonitor()
    from app.knowledge import Indexer
    knowledge = Indexer()
    try:
        await knowledge.start()
        await cancellation.start()
        await recovery.start()
        await relay.start()
        if get_settings().enable_fair_scheduler:
            await scheduler.start()
        else:
            async with db_session() as s:
                live = (await s.execute(select(ScheduledCase.id).where(
                    ScheduledCase.state.in_(LIVE)).limit(1))).scalar_one_or_none()
                if live is not None:
                    raise RuntimeError("Drain B06 tickets before disabling ENABLE_FAIR_SCHEDULER")
        await _fail_orphaned_runs()
        yield
    finally:
        await knowledge.stop()
        await cancellation.stop()
        await recovery.stop()
        await scheduler.stop()
        await relay.stop()


def create_app() -> FastAPI:
    from app.redaction import install_log_redaction

    install_log_redaction()
    app = FastAPI(title="TraceCase", version="0.1.0", lifespan=lifespan)
    from app.capacity import router as capacity_router

    app.include_router(capacity_router)
    from app.network_policy import NetworkPolicyError
    from fastapi.responses import JSONResponse

    @app.exception_handler(NetworkPolicyError)
    async def network_policy_error(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=403 if str(exc).endswith("BLOCKED") else 503)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins(get_settings()),
        allow_credentials=get_settings().app_env == "production",
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(public_router)
    app.include_router(router)
    app.include_router(artifact_router)
    from app.knowledge_api import router as knowledge_router
    app.include_router(knowledge_router)
    from app.requirement_drafts_api import router as requirement_drafts_router
    app.include_router(requirement_drafts_router)
    from app.memory_api import router as memory_router
    app.include_router(memory_router)
    from app.fault_analysis_api import router as fault_analysis_router
    app.include_router(fault_analysis_router)
    from app.parallel_review_api import router as parallel_review_router
    app.include_router(parallel_review_router)
    from app.delivery_api import router as delivery_router
    app.include_router(delivery_router)
    from app.materials_api import router as materials_router
    app.include_router(materials_router)
    from app.retrieval_api import router as retrieval_router
    app.include_router(retrieval_router)
    from app.design_api import router as design_router
    app.include_router(design_router)
    from app.execution_api import router as execution_router
    app.include_router(execution_router)
    from app.defect_api import router as defect_router
    app.include_router(defect_router)
    from app.operations_api import router as operations_router
    app.include_router(operations_router)
    from app.product_assets import DeliveryError

    @app.exception_handler(DeliveryError)
    async def delivery_error(request, exc):
        return JSONResponse({"detail": {"code": str(exc)}}, status_code=exc.status)

    from app.maintenance import MaintenanceError

    @app.exception_handler(MaintenanceError)
    async def maintenance_error(request, exc):
        return JSONResponse({"detail": {"code": str(exc)}}, status_code=409)

    # Artifact paths are handled only by authenticated routes, including legacy URLs.
    s = get_settings()
    os.makedirs(s.artifact_dir, exist_ok=True)

    @app.middleware("http")
    async def local_review_guard(request, call_next):
        if s.delivery_operations_workspace and request.method not in {"GET", "HEAD", "OPTIONS"}:
            marker = Path(s.delivery_operations_workspace) / "operations/maintenance.json"
            if marker.exists():
                return JSONResponse(status_code=423, content={"detail": {"code": "CONSISTENT_BACKUP_MAINTENANCE"}})
        if (s.local_review_only and request.method not in {"GET", "HEAD", "OPTIONS"}
                and request.url.path not in {"/api/auth/login", "/api/auth/logout", "/api/auth/onboarded"}):
            return JSONResponse(status_code=423, content={"detail": {
                "code": "LOCAL_REVIEW_ONLY", "message": "隔离实例处于只读预览，暂未开放此操作。"}})
        if s.local_workflow_only and request.method not in {"GET", "HEAD", "OPTIONS"}:
            import re
            parts = request.url.path.strip("/").split("/")
            delivery_path = len(parts) >= 4 and parts[:2] == ["api", "projects"] and parts[3] == "delivery"
            memory_rule_path = re.fullmatch(r"/api/projects/\d+/memory(?:/[a-f0-9]{32}(?:/review)?)?",
                                            request.url.path)
            allowed = (delivery_path or memory_rule_path or request.url.path in {"/api/auth/login", "/api/auth/logout", "/api/auth/onboarded"}
                       or request.url.path.startswith("/api/admin/operations")
                       or request.method == "POST" and request.url.path == "/api/projects"
                       or request.method == "DELETE" and re.fullmatch(
                           r"/api/(?:testcases/\d+|runs/\d+|projects/\d+/knowledge/documents/[^/]+)", request.url.path))
            if not allowed:
                return JSONResponse(status_code=423, content={"detail": {
                    "code": "WORKFLOW_FOUNDATION_ONLY", "message": "当前实例仅开放测试资产与人工工作流，网页执行尚未开放。"}})
        return await call_next(request)

    @app.middleware("http")
    async def artifact_headers(request, call_next):
        response = await call_next(request)
        if request.url.path.startswith(("/artifacts", "/api/results/", "/api/attempts/")) or (
            request.url.path.startswith("/api/projects/") and any(part in request.url.path for part in ("/knowledge", "/requirement-drafts"))
        ):
            from app.artifacts import PRIVATE_HEADERS

            response.headers.update(PRIVATE_HEADERS)
        return response

    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok"}

    # Serve the built SPA (Docker image sets WEB_DIST=/app/web_dist). Registered
    # last so /api, /artifacts and /health win; unknown paths fall back to
    # index.html for client-side routing.
    if s.web_dist and os.path.isdir(s.web_dist):
        web_root = Path(s.web_dist).resolve()
        if Path(s.artifact_dir).resolve().is_relative_to(web_root):
            raise RuntimeError("Artifact storage must be outside the public web directory")
        index = os.path.join(s.web_dist, "index.html")

        @app.get("/{full_path:path}")
        async def spa(full_path: str) -> FileResponse:
            candidate = (web_root / full_path).resolve()
            if not candidate.is_relative_to(web_root) or full_path.split("/")[0] in {"artifacts", "api"}:
                raise HTTPException(404, "Not found")
            if full_path and candidate.is_file():
                return FileResponse(candidate)
            return FileResponse(index)

    return app


app = create_app()
