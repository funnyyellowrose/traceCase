"""A02: migrate an isolated database, import legacy rows, and launch without automation."""
from __future__ import annotations

import argparse
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time

from sqlalchemy import MetaData, create_engine, select, text

from app import maintenance as m
from app import workspace_baseline as baseline


def import_legacy(source_path, target_path):
    source_url = f"sqlite+aiosqlite:///{source_path}"
    target_url = f"sqlite+aiosqlite:///{target_path}"
    m.require(not target_path.exists(), "IMPORT_TARGET_EXISTS")
    before = m.inspect_db(source_url)
    m.require(not before["busy_tables"], "ACTIVE_OR_UNREVIEWED_WORK_EXISTS")
    # Copy the legacy child rows into their original schema before folding them.
    names = before["counts"].keys()
    if names & m.FIRST_MERGED_TABLES.keys():
        copy_revision = "r01a20261116"
    elif names & m.MERGED_TABLES.keys():
        copy_revision = "s01a20261127"
    else:
        copy_revision = "head"
    m.migrate(target_url, copy_revision)
    source = create_engine(f"sqlite:///{source_path}")
    target = create_engine(f"sqlite:///{target_path}")
    try:
        old, new = MetaData(), MetaData()
        old.reflect(bind=source)
        new.reflect(bind=target)
        with source.connect() as reader, target.begin() as writer:
            for table in old.sorted_tables:
                if table.name == "alembic_version":
                    continue
                m.require(table.name in new.tables, "LEGACY_TABLE_NOT_MAPPED")
                destination = new.tables[table.name]
                m.require(set(table.c.keys()) <= set(destination.c.keys()), "LEGACY_COLUMN_NOT_MAPPED")
                m.require(not writer.execute(select(destination).limit(1)).first(), "IMPORT_TARGET_NOT_EMPTY")
                rows = reader.execute(select(table)).mappings().all()
                if rows:
                    writer.execute(destination.insert(), [dict(row) for row in rows])
            m.require(not writer.execute(text("PRAGMA foreign_key_check")).all(), "IMPORTED_REFERENCES_INVALID")
        if copy_revision != "head":
            m.migrate(target_url)
        after = m.inspect_db(target_url, projection=before["columns"])
        for table, count in before["counts"].items():
            if table != "alembic_version":
                m.require(after["counts"].get(table) == count, "IMPORT_ROW_COUNT_CHANGED")
                m.require(after["table_sha256"].get(table) == before["table_sha256"][table], "IMPORT_DATA_CHANGED")
        return before, m.inspect_db(target_url)
    finally:
        source.dispose()
        target.dispose()


def initialize(bundle, destination, *, port=8100, mode="review"):
    bundle, destination = Path(bundle).absolute(), Path(destination).absolute()
    manifest = baseline.verify(bundle)
    m.require(not destination.exists() and not destination.is_symlink(), "WORKSPACE_TARGET_EXISTS")
    m.require(not destination.resolve().is_relative_to(bundle.resolve())
              and not bundle.resolve().is_relative_to(destination.resolve()), "WORKSPACE_TARGET_OVERLAP")
    m.require(1024 <= port <= 65535, "LOCAL_PORT_INVALID")
    m.require(mode in {"review", "workflow"}, "WORKSPACE_MODE_INVALID")
    destination.mkdir(parents=True, mode=0o700)
    before, after = import_legacy(bundle / "data/database.sqlite", destination / "testpilot.sqlite")
    shutil.copytree(bundle / "data/artifacts", destination / "artifacts")
    (destination / "locks").mkdir(mode=0o700)
    recovery = json.loads((bundle / "secrets/recovery.json").read_text())
    password = secrets.token_urlsafe(24)
    recovery.update({
        "app_env": "development", "local_review_only": True,
        "database_url": f"sqlite+aiosqlite:///{destination / 'testpilot.sqlite'}",
        "artifact_dir": str(destination / "artifacts"), "redis_url": "", "delivery_redis_url": "", "s3_endpoint": "",
        "task_broker_url": "", "delivery_broker_url": "", "task_result_redis_url": "", "account_lease_redis_url": "",
        "auth_enabled": True, "shared_workspace": False, "jwt_secret": secrets.token_urlsafe(48),
        "admin_email": "local-review@example.test", "admin_password": password,
        "web_dist": str(m.ROOT / "web/dist"), "public_base_url": f"http://127.0.0.1:{port}",
        "knowledge_model_cache": str(destination / "model-cache"),
    })
    for key in list(recovery):
        if key.startswith("enable_"):
            recovery[key] = False
        if key.endswith("_lock_path"):
            recovery[key] = str(destination / "locks" / Path(recovery[key]).name)
    recovery.update(local_review_only=mode == "review", local_workflow_only=mode == "workflow",
                    enable_delivery_workflow=mode == "workflow")
    baseline.write_json(destination / "settings.json", recovery)
    baseline.write_json(destination / "login.json", {"email": recovery["admin_email"], "password": password})
    baseline.protect(destination)
    from app.config import Settings
    fresh_settings = Settings(_env_file=None, **recovery)
    m.inspect_db(fresh_settings.database_url, fresh_settings.secret_key)
    report = {
        "format": "testpilot-local-workspace-v1", "created_at": datetime.now(UTC).isoformat(),
        "baseline_sha256": m.digest(bundle / "manifest.json"), "source_state": before,
        "imported_state": after, "source_limitations": manifest["limitations"],
        "database_backend": "sqlite", "redis_worker_database": "pending-b06-concurrency-validation",
        "port": port, "automation_enabled": False,
        "mode": mode,
    }
    baseline.write_json(destination / "workspace.json", report)
    return report


def launch(workspace):
    workspace = Path(workspace).resolve()
    report = json.loads((workspace / "workspace.json").read_text())
    profile = workspace / "settings.json"
    m.require(profile.is_file(), "WORKSPACE_SETTINGS_REQUIRED")
    os.environ["TRACECASE_SETTINGS_FILE"] = str(profile)
    from app.config import get_settings
    get_settings.cache_clear()
    settings = get_settings()
    expected_database = f"sqlite+aiosqlite:///{workspace / 'testpilot.sqlite'}"
    m.require(settings.database_url == expected_database
              and Path(settings.artifact_dir).resolve() == workspace / "artifacts", "WORKSPACE_PATH_MISMATCH")
    mode = report.get("mode", "review")
    if (workspace / "queue.json").is_file():
        queue_config = json.loads((workspace / "queue.json").read_text())
        m.require(not queue_config.get("requires_reconfiguration"), "RESTORE_REQUIRES_DEDICATED_BROKER")
    m.require(mode in {"review", "workflow"}, "WORKSPACE_MODE_INVALID")
    m.require(settings.local_review_only == (mode == "review")
              and settings.local_workflow_only == (mode == "workflow")
              and settings.enable_delivery_workflow == (mode == "workflow")
              and not settings.task_broker and not any(value for key, value in settings.model_dump().items()
                      if key.startswith("enable_") and key not in {"enable_delivery_workflow", "enable_delivery_queue"}),
              "WORKSPACE_AUTOMATION_MUST_BE_DISABLED")
    from alembic.script import ScriptDirectory
    state = m.inspect_db(settings.database_url, settings.secret_key)
    m.require(state["revisions"] == sorted(ScriptDirectory(str(m.ROOT / "alembic")).get_heads()),
              "WORKSPACE_MIGRATION_REQUIRED")
    with socket.socket() as probe:
        # A stopped Uvicorn socket may still have TIME_WAIT connections.
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", report["port"]))
        except OSError:
            raise m.MaintenanceError("WORKSPACE_PORT_IN_USE") from None
    import uvicorn
    uvicorn.run("app.main:app", host="127.0.0.1", port=report["port"])


def start(workspace):
    workspace = Path(workspace).resolve()
    record = workspace / "process.json"
    m.require(not record.exists(), "WORKSPACE_PROCESS_RECORD_EXISTS")
    log_path = workspace / "server.log"
    m.require(not log_path.is_symlink(), "SYMLINK_REJECTED")
    with log_path.open("ab") as log:
        os.chmod(log_path, 0o600)
        process = subprocess.Popen([sys.executable, "-m", "app.local_workspace", "serve", "--workspace", str(workspace)],
                                   cwd=m.ROOT, stdout=log, stderr=log, start_new_session=True)
    baseline.write_json(record, {"pid": process.pid, "start_ticks": Path(f"/proc/{process.pid}/stat").read_text().split()[21]})
    return process.pid


def stop(workspace):
    workspace = Path(workspace).resolve()
    record = workspace / "process.json"
    data = json.loads(record.read_text())
    proc = Path(f"/proc/{data['pid']}")
    if proc.exists() and proc.joinpath("stat").read_text().split()[2] != "Z":
        m.require(proc.joinpath("stat").read_text().split()[21] == data["start_ticks"], "PROCESS_IDENTITY_CHANGED")
        arguments = proc.joinpath("cmdline").read_bytes().split(b"\0")
        m.require(b"app.local_workspace" in arguments and str(workspace).encode() in arguments, "PROCESS_IDENTITY_CHANGED")
        os.kill(data["pid"], signal.SIGTERM)
        for _ in range(50):
            if not proc.exists() or proc.joinpath("stat").read_text().split()[2] == "Z":
                break
            time.sleep(.1)
        else:
            raise m.MaintenanceError("WORKSPACE_STOP_PENDING")
    record.unlink()


def main():
    parser = argparse.ArgumentParser(description="Isolated A02 workspace; prints no secrets")
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init")
    init.add_argument("--bundle", required=True)
    init.add_argument("--destination", required=True)
    init.add_argument("--port", type=int, default=8100)
    init.add_argument("--mode", choices=("review", "workflow"), default="review")
    serve = commands.add_parser("serve")
    serve.add_argument("--workspace", required=True)
    for name in ("start", "stop"):
        command = commands.add_parser(name)
        command.add_argument("--workspace", required=True)
    args = parser.parse_args()
    try:
        if args.command == "init":
            report = initialize(args.bundle, args.destination, port=args.port, mode=args.mode)
            print(json.dumps({"status": "ok", "revisions": report["imported_state"]["revisions"],
                              "legacy_tables": len(report["source_state"]["counts"]),
                              "automation_enabled": False, "port": report["port"]}))
        elif args.command == "serve":
            launch(args.workspace)
        elif args.command == "start":
            print(json.dumps({"status": "starting", "pid": start(args.workspace)}))
        else:
            stop(args.workspace)
            print(json.dumps({"status": "stopped"}))
    except m.MaintenanceError as error:
        print(json.dumps({"status": "rejected", "code": str(error)}))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
