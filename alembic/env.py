"""Alembic env — async engine, metadata + url pulled from app.config."""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy.ext.asyncio import async_engine_from_config
from sqlalchemy.pool import NullPool

from app.config import get_settings
from app.models import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

database_url = config.attributes.get("maintenance_database_url", get_settings().database_url)
# ConfigParser treats percent-encoded credentials as interpolation otherwise.
config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
target_metadata = Base.metadata


def configure(**kwargs):
    context.configure(**kwargs)
    if get_settings().app_env == "production":
        original = context.get_context().opts["fn"]

        def guarded(revisions, migration_context):
            from alembic.runtime.migration import RevisionStep

            steps = list(original(revisions, migration_context))
            if any(not isinstance(step, RevisionStep) or not step.is_upgrade for step in steps):
                raise RuntimeError("PRODUCTION_DOWNGRADE_OR_STAMP_REJECTED")
            return steps

        context.configure(**kwargs, fn=guarded)


def do_run_migrations(connection) -> None:
    configure(connection=connection, target_metadata=target_metadata, render_as_batch=True)
    with context.begin_transaction():
        context.run_migrations()


async def run_async() -> None:
    engine = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=NullPool,
    )
    async with engine.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await engine.dispose()


def run_offline() -> None:
    configure(
        url=database_url, target_metadata=target_metadata, literal_binds=True
    )
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    run_offline()
else:
    asyncio.run(run_async())
