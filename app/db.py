"""Async sessions and explicit schema checks for migrated delivery workspaces."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import get_settings
from app.models import Base

_engine = None
_Session: async_sessionmaker[AsyncSession] | None = None


def _ensure() -> async_sessionmaker[AsyncSession]:
    global _engine, _Session
    if _Session is None:
        # NullPool: never reuse a connection across event loops. Celery tasks each spin a
        # fresh loop via asyncio.run(), and pooled asyncpg connections bound to a prior
        # loop raise "another operation is in progress". A fresh connection per session is
        # cheap enough for this internal tool and kills that whole bug class.
        _engine = create_async_engine(get_settings().database_url, future=True, poolclass=NullPool)
        import os
        if os.environ.get("EXECUTION_TIMELINE_DIR"):
            from sqlalchemy import event
            import time
            from app.execution_timeline import emit

            @event.listens_for(_engine.sync_engine, "before_cursor_execute")
            def before(conn, cursor, statement, parameters, context, executemany):
                context.c04_started = time.monotonic()
                emit("sql_start", query_id=id(context), operation=statement.split()[0])

            @event.listens_for(_engine.sync_engine, "after_cursor_execute")
            def after(conn, cursor, statement, parameters, context, executemany):
                emit("sql_end", query_id=id(context), duration_ms=round((time.monotonic()-context.c04_started)*1000, 3))
        _Session = async_sessionmaker(_engine, expire_on_commit=False)
    return _Session


async def init_db() -> None:
    if get_settings().enable_delivery_workflow:
        from pathlib import Path
        from alembic.script import ScriptDirectory
        from sqlalchemy import inspect, text

        _ensure()
        async with _engine.connect() as connection:
            def check(sync):
                inspector = inspect(sync)
                tables = set(inspector.get_table_names())
                expected = {"product_asset", "product_version", "product_dependency", "product_review",
                            "issue", "run", "run_result", "workflow_instance", "workflow_stage", "workflow_todo", "workflow_event", "workflow_action",
                            "workflow_context", "workflow_budget", "workflow_model_call", "retention_record",
                            "workflow_queue_gate", "workflow_dispatch", "material_upload", "delivery_service_job",
                            "material_parse", "retrieval_index", "retrieval_chunk",
                            "retrieval_head", "retrieval_query", "survey_grant", "survey_capture",
                            "draft_publication", "design_issue", "change_impact", "execution_plan", "plan_check",
                            "execution_target", "execution_evidence", "execution_binding",
                            "execution_flow", "execution_node", "execution_resource",
                            "delivery_decision", "defect_retest", "report_preference"}
                if "alembic_version" not in tables or not expected <= tables:
                    raise RuntimeError("DELIVERY_DATABASE_MIGRATION_REQUIRED")
                revisions = set(sync.execute(text("SELECT version_num FROM alembic_version")).scalars())
                heads = set(ScriptDirectory(str(Path(__file__).resolve().parents[1] / "alembic")).get_heads())
                if revisions != heads:
                    raise RuntimeError("DELIVERY_DATABASE_REVISION_MISMATCH")
                for name in expected:
                    if set(Base.metadata.tables[name].columns.keys()) != {c["name"] for c in inspector.get_columns(name)}:
                        raise RuntimeError("DELIVERY_DATABASE_SCHEMA_MISMATCH")
                if sync.dialect.name == "sqlite":
                    triggers = set(sync.execute(text("SELECT name FROM sqlite_master WHERE type='trigger'")).scalars())
                    required = {f"{name}_{operation}_immutable" for name in
                                ("product_version", "product_dependency", "product_review", "workflow_event", "workflow_context",
                                 "material_upload", "material_parse", "retrieval_chunk", "retrieval_query", "survey_capture",
                                 "draft_publication", "change_impact", "execution_plan", "plan_check", "execution_evidence", "delivery_decision")
                                for operation in ("update", "delete")}
                    required |= {"retrieval_index_update_ready", "retrieval_index_delete_ready", "retrieval_chunk_insert_ready"}
                    required |= {"workflow_model_call_response_update_immutable", "workflow_model_call_response_delete_immutable",
                                 "material_parse_insert_publication_complete", "issue_delivery_source_guard",
                                 "issue_delivery_status_guard", "issue_delivery_delete_guard"}
                    if not required <= triggers:
                        raise RuntimeError("DELIVERY_IMMUTABILITY_GUARDS_REQUIRED")
            await connection.run_sync(check)
        return
    if get_settings().app_env == "production":
        from app.deployment import verify_database

        await verify_database(get_settings())
        _ensure()
        return
    _ensure()
    assert _engine is not None
    async with _engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


@asynccontextmanager
async def db_session(*, fenced: bool = True) -> AsyncIterator[AsyncSession]:
    session = _ensure()()
    try:
        from app.recovery import fence

        if fenced:
            await fence(session, write=False)
        yield session
        if fenced:
            from app.cancellation import fence as cancellation_fence

            await cancellation_fence(session)
            await fence(session, write=True)
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    finally:
        await session.close()
