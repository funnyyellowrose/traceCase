"""B17 offline backup/restore and forward migrations. Never emit configuration values."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import closing
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import sqlite3
import stat
import subprocess
import tempfile

from sqlalchemy import MetaData, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

ROOT = Path(__file__).resolve().parents[1]
FIRST_MERGED_TABLES = {
    "case_coverage_review": ("product_review", "coverage_sha256", {
        "review_id": "id", "case_version_id": "version_id", "payload": "coverage_payload",
        "sha256": "coverage_sha256",
    }),
    "workflow_response": ("workflow_model_call", "response_id", {
        "id": "response_id", "call_id": "id", "payload": "response_payload",
        "sha256": "response_sha256", "created_at": "response_created_at",
    }),
}
MERGED_TABLES = {
    **FIRST_MERGED_TABLES,
    "parallel_review": ("run_result", "review_identity", {
        "result_id": "id", "identity": "review_identity", "status": "review_status",
        "expires_at": "review_expires_at", "view": "review_view",
    }),
    "fault_analysis": ("run_result", "fault_revision", {
        "result_id": "id", "revision": "fault_revision", "version": "fault_version",
        "checkpoint": "fault_checkpoint", "view": "fault_view",
    }),
    "run_memory": ("run", "memory_case_id", {
        "run_id": "id", "case_id": "memory_case_id", "selected": "memory_selected",
        "applied": "memory_applied", "checks": "memory_checks",
    }),
    "execution_work": ("workflow_stage", "work_plan_id", {
        "id": "id", "project_id": "work_project_id", "plan_id": "work_plan_id",
        "case_version_id": "work_case_version_id", "descriptor": "work_descriptor", "sha256": "work_sha256",
        "result": "work_result", "created_at": "work_created_at",
    }),
    "material_publication": ("material_parse", "publication_id", {
        "id": "publication_id", "parse_id": "id", "version_id": "publication_version_id",
        "actor": "publication_actor", "acknowledged_warnings": "publication_warnings",
        "created_at": "publication_created_at",
    }),
    "delivery_defect": ("issue", "defect_revision", {
        "issue_id": "id", "project_id": "project_id", "source": "defect_source",
        "source_sha256": "defect_source_sha256", "revision": "defect_revision",
        "classification": "defect_classification", "state": "defect_state", "fixed_build": "defect_fixed_build",
    }),
}
BUSY = {
    "run": ("status", {"pending", "running"}),
    "run_attempt": ("status", {"running"}),
    "scheduled_case": ("state", {"queued", "running", "quarantined"}),
    "delivery_case": ("state", {"pending", "publishing", "published", "running", "quarantined"}),
    "recovery_execution": ("state", {"active", "review"}),
    "cancellation_case": ("state", {"active", "stopping", "quarantined"}),
    "cancellation_request": ("state", {"requested"}),
    "workflow_stage": ("state", {"queued", "running", "needs_verification"}),
    "workflow_dispatch": ("state", {"pending", "publishing", "published", "running", "cancelling", "unknown"}),
    "workflow_model_call": ("state", {"reserved"}),
    "delivery_service_job": ("state", {"queued", "running", "needs_verification"}),
}


class MaintenanceError(ValueError):
    pass


def require(condition, code):
    if not condition:
        raise MaintenanceError(code)


def digest(path):
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def key_id(settings):
    return hashlib.sha256(settings.secret_key.encode()).hexdigest() if settings.secret_key else None


def source_id(settings):
    url = make_url(settings.database_url)
    if url.drivername == "sqlite+aiosqlite":
        identity = str(Path(url.database).resolve())
    else:
        identity = str(url.set(password=None).render_as_string(hide_password=True))
    return hashlib.sha256(identity.encode()).hexdigest()


def backend(url):
    driver = make_url(url).drivername
    require(driver in {"sqlite+aiosqlite", "postgresql+asyncpg"}, "DATABASE_DRIVER_UNSUPPORTED")
    return "sqlite" if driver == "sqlite+aiosqlite" else "postgresql"


def sqlite_path(url):
    value = make_url(url).database
    require(value and value != ":memory:", "DATABASE_FILE_REQUIRED")
    return Path(value).absolute()


def safe_tree(root):
    """No archives, links, devices or hardlinks; all inventory paths are relative."""
    root = Path(root)
    require(not root.is_symlink(), "SYMLINK_REJECTED")
    require(root.is_dir(), "DIRECTORY_REQUIRED")
    files = {}
    for folder, directories, names in os.walk(root, followlinks=False):
        for name in directories:
            require(not (Path(folder) / name).is_symlink(), "SYMLINK_REJECTED")
        for name in names:
            path = Path(folder) / name
            info = path.lstat()
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "UNSAFE_FILE_REJECTED")
            files[path.relative_to(root).as_posix()] = {"bytes": info.st_size, "sha256": digest(path)}
    return dict(sorted(files.items()))


def local_reference(value):
    if not value:
        return None
    require(isinstance(value, str) and value.startswith("/artifacts/"), "EXTERNAL_ARTIFACT_BACKUP_UNSUPPORTED")
    from app.artifacts import valid_key

    try:
        return valid_key(value[len("/artifacts/"):])
    except ValueError:
        raise MaintenanceError("ARTIFACT_REFERENCE_INVALID") from None


def database_state(connection, projection=None):
    """Logical digest includes every table/row, not just counts or timestamps."""
    metadata = MetaData()
    metadata.reflect(bind=connection)
    counts, hashes, busy, refs, columns = {}, {}, [], set(), {}
    revisions = []
    unresolved = 0
    names = set(metadata.tables)
    if projection is not None:
        names.update(projection.keys() & MERGED_TABLES.keys())
    for name in sorted(names):
        if name not in metadata.tables:
            parent, present, old_to_new = MERGED_TABLES[name]
            table = metadata.tables.get(parent)
            if table is None or not set(old_to_new.values()) <= set(table.c.keys()):
                continue
            fields = [table.c[old_to_new[key]].label(key) for key in projection[name]]
            statement = select(*fields).where(table.c[present].is_not(None))
        else:
            table = metadata.tables[name]
            fields = list(table.c)
            if projection is not None and name in projection:
                fields = [table.c[key] for key in projection[name]]
            statement = select(*fields)
        columns[name] = [field.name for field in fields]
        rows = connection.execute(statement).mappings()
        row_hashes = []
        for row in rows:
            data = dict(row)
            encoded = json.dumps(data, sort_keys=True, default=str, ensure_ascii=True).encode()
            row_hashes.append(hashlib.sha256(encoded).hexdigest())
            if name == "alembic_version":
                revisions.append(data["version_num"])
            if name in BUSY:
                field, states = BUSY[name]
                if data.get(field) in states:
                    busy.append(name)
            if name in {"browser_pool", "account_lease_pool", "model_quota_pool"} and data.get("leases"):
                busy.append(name)
            if name == "workflow_action" and data.get("protected"):
                busy.append(name)
            if name in {"run_result", "run_attempt"}:
                values = [data.get("video_url"), data.get("trace_url")]
                values.append((data.get("terminal_evidence") or {}).get("screenshot_url"))
                values.extend(item.get("screenshot") for item in data.get("diagnostics") or [] if isinstance(item, dict))
                for value in values:
                    try:
                        ref = local_reference(value)
                    except MaintenanceError:
                        unresolved += 1
                    else:
                        if ref:
                            refs.add(ref)
        counts[name] = len(row_hashes)
        hashes[name] = hashlib.sha256("".join(sorted(row_hashes)).encode()).hexdigest()
    return {"revisions": sorted(revisions), "counts": counts, "columns": columns, "table_sha256": hashes,
            "content_sha256": hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest(),
            "busy_tables": sorted(set(busy)), "artifact_references": sorted(refs),
            "unresolved_artifact_references": unresolved}


def check_encryption(connection, secret_key):
    from cryptography.fernet import Fernet, InvalidToken

    metadata = MetaData()
    metadata.reflect(bind=connection)
    values = []
    if "credential" in metadata.tables:
        table = metadata.tables["credential"]
        fields = [table.c[name] for name in ("secret", "session_bundle") if name in table.c]
        for row in connection.execute(select(*fields)):
            values.extend(value for value in row if value)
    if "app_setting" in metadata.tables:
        table = metadata.tables["app_setting"]
        values.extend(connection.execute(select(table.c.value).where(table.c.secret == True)).scalars())
    try:
        for value in filter(None, values):
            Fernet(secret_key.encode()).decrypt(value.encode())
    except (ValueError, InvalidToken):
        raise MaintenanceError("ENCRYPTED_DATA_KEY_INVALID") from None


async def inspect_database(url, secret_key=None, projection=None):
    if backend(url) == "sqlite":
        require(sqlite_path(url).is_file(), "DATABASE_NOT_FOUND")
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with asyncio.timeout(120), engine.connect() as connection:
            if secret_key is not None:
                await connection.run_sync(lambda c: check_encryption(c, secret_key))
            return await connection.run_sync(lambda c: database_state(c, projection))
    finally:
        await engine.dispose()


def inspect_db(url, secret_key=None, projection=None):
    return asyncio.run(inspect_database(url, secret_key, projection))


def pg_command(command, url, file):
    require(shutil.which(command), "POSTGRES_CLIENT_REQUIRED")
    parsed = make_url(url)
    environment = {**os.environ, "PGHOST": parsed.host or "", "PGPORT": str(parsed.port or 5432),
                   "PGUSER": parsed.username or "", "PGPASSWORD": parsed.password or "",
                   "PGDATABASE": parsed.database or "", "PGCONNECT_TIMEOUT": "10"}
    # Credentials stay in child environment, never arguments or diagnostics.
    allowed_query = {"sslmode", "sslrootcert", "sslcert", "sslkey"}
    require(not set(parsed.query) - allowed_query, "POSTGRES_URL_OPTIONS_UNSUPPORTED")
    environment.update({"PG" + key.upper(): value for key, value in parsed.query.items()})
    args = [command, "--no-password"]
    if command == "pg_dump":
        args += ["--format=custom", "--no-owner", "--no-acl", "--file", str(file)]
    else:
        args += ["--exit-on-error", "--single-transaction", "--no-owner", "--no-acl",
                 "--dbname", parsed.database or "", str(file)]
    result = subprocess.run(args, env=environment, capture_output=True, timeout=600)
    require(result.returncode == 0, "POSTGRES_TOOL_FAILED")


def migrate(url, target="head"):
    from alembic import command
    from alembic.config import Config

    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "alembic"))
    config.attributes["maintenance_database_url"] = url
    command.upgrade(config, target)


def validate_revision(revisions):
    from alembic.script import ScriptDirectory

    require(len(revisions) == 1, "VERSIONED_DATABASE_REQUIRED")
    scripts = ScriptDirectory(str(ROOT / "alembic"))
    allowed = {item.revision for item in scripts.walk_revisions()}
    require(revisions[0] in allowed, "DATABASE_REVISION_UNKNOWN")


def backup(settings, destination, *, offline=False):
    require(offline, "OFFLINE_CONFIRMATION_REQUIRED")
    require(not settings.s3_endpoint, "EXTERNAL_ARTIFACT_BACKUP_UNSUPPORTED")
    destination = Path(destination).absolute()
    artifacts = Path(settings.artifact_dir).absolute()
    require(not artifacts.is_symlink(), "SYMLINK_REJECTED")
    require(not destination.exists() and not destination.is_symlink(), "BACKUP_DESTINATION_EXISTS")
    require(not destination.is_relative_to(artifacts.resolve()), "BACKUP_INSIDE_ARTIFACTS_REJECTED")
    before = inspect_db(settings.database_url, settings.secret_key)
    require(not before["unresolved_artifact_references"], "EXTERNAL_OR_INVALID_ARTIFACT_REFERENCES")
    require(not before["busy_tables"], "ACTIVE_OR_UNREVIEWED_WORK_EXISTS")
    source_files = safe_tree(artifacts) if artifacts.exists() else {}
    require(set(before["artifact_references"]) <= set(source_files), "REFERENCED_ARTIFACT_MISSING")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".b17-", dir=destination.parent) as temporary:
        staging = Path(temporary)
        kind = backend(settings.database_url)
        payload = staging / ("database.sqlite" if kind == "sqlite" else "database.dump")
        if kind == "sqlite":
            with closing(sqlite3.connect(sqlite_path(settings.database_url).as_uri() + "?mode=ro", uri=True)) as source:
                with closing(sqlite3.connect(payload)) as target:
                    source.backup(target)
                    require(target.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "DATABASE_INTEGRITY_FAILED")
            require(inspect_db(f"sqlite+aiosqlite:///{payload}") == before, "SOURCE_CHANGED_DURING_BACKUP")
        else:
            pg_command("pg_dump", settings.database_url, payload)
        if artifacts.exists():
            shutil.copytree(artifacts, staging / "artifacts")
        else:
            (staging / "artifacts").mkdir()
        require(safe_tree(staging / "artifacts") == source_files, "ARTIFACTS_CHANGED_DURING_BACKUP")
        require(inspect_db(settings.database_url) == before, "SOURCE_CHANGED_DURING_BACKUP")
        require((safe_tree(artifacts) if artifacts.exists() else {}) == source_files, "ARTIFACTS_CHANGED_DURING_BACKUP")
        manifest = {"format": "testpilot-backup-v1", "created_at": datetime.now(UTC).isoformat(),
                    "backend": kind, "database_file": payload.name, "source_id": source_id(settings),
                    "key_id": key_id(settings), "state": before, "files": safe_tree(staging)}
        (staging / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        for folder, _, names in os.walk(staging):
            os.chmod(folder, 0o700)
            for name in names:
                os.chmod(Path(folder) / name, 0o600)
                with open(Path(folder) / name, "rb") as stream:
                    os.fsync(stream.fileno())
        # Reserve destination exclusively: another invocation cannot be overwritten.
        destination.mkdir(mode=0o700)
        try:
            for path in sorted(staging.iterdir(), key=lambda p: p.name == "manifest.json"):
                shutil.move(str(path), destination / path.name)
            verify(destination)
            for directory in (destination, destination.parent):
                descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
        except BaseException:
            shutil.rmtree(destination)
            raise
    return manifest


def verify(bundle):
    bundle = Path(bundle).absolute()
    inventory = safe_tree(bundle)
    require("manifest.json" in inventory, "MANIFEST_REQUIRED")
    try:
        manifest = json.loads((bundle / "manifest.json").read_text())
        require(manifest["format"] == "testpilot-backup-v1", "BACKUP_FORMAT_UNSUPPORTED")
        kind = manifest["backend"]
        require(kind in {"sqlite", "postgresql"}, "BACKUP_FORMAT_UNSUPPORTED")
        require(manifest["database_file"] == ("database.sqlite" if kind == "sqlite" else "database.dump"), "DATABASE_PAYLOAD_INVALID")
        files = manifest["files"]
        require(isinstance(files, dict), "MANIFEST_INVALID")
        for name in files:
            path = PurePosixPath(name)
            require(not path.is_absolute() and ".." not in path.parts and "\\" not in name,
                    "MANIFEST_PATH_INVALID")
            require(name == manifest["database_file"] or name.startswith("artifacts/"), "MANIFEST_PATH_INVALID")
        require({name: data for name, data in inventory.items() if name != "manifest.json"} == files,
                "BACKUP_CHECKSUM_MISMATCH")
        require(manifest["database_file"] in files, "DATABASE_PAYLOAD_INVALID")
        require(all("artifacts/" + ref in files for ref in manifest["state"]["artifact_references"]),
                "REFERENCED_ARTIFACT_MISSING")
        require(not manifest["state"]["busy_tables"], "ACTIVE_OR_UNREVIEWED_WORK_EXISTS")
        require(not manifest["state"]["unresolved_artifact_references"], "EXTERNAL_OR_INVALID_ARTIFACT_REFERENCES")
        if kind == "sqlite":
            payload = bundle / manifest["database_file"]
            with closing(sqlite3.connect(payload.as_uri() + "?mode=ro", uri=True)) as connection:
                require(connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "DATABASE_INTEGRITY_FAILED")
            require(inspect_db(f"sqlite+aiosqlite:///{payload}") == manifest["state"], "BACKUP_STATE_MISMATCH")
    except (KeyError, TypeError, json.JSONDecodeError):
        raise MaintenanceError("MANIFEST_INVALID") from None
    return manifest


def restore(settings, bundle, database, artifacts, *, offline=False):
    require(offline, "OFFLINE_CONFIRMATION_REQUIRED")
    manifest = verify(bundle)
    require(manifest["key_id"] == key_id(settings), "ENCRYPTION_KEY_MISMATCH")
    require(not settings.s3_endpoint, "EXTERNAL_ARTIFACT_BACKUP_UNSUPPORTED")
    artifacts = Path(artifacts).absolute()
    require(not artifacts.exists() and not artifacts.is_symlink(), "RESTORE_TARGET_EXISTS")
    require(artifacts.resolve() != Path(settings.artifact_dir).resolve(), "LIVE_ARTIFACT_TARGET_REJECTED")
    live_root = Path(settings.artifact_dir).resolve()
    require(not artifacts.resolve().is_relative_to(live_root) and not live_root.is_relative_to(artifacts.resolve()),
            "LIVE_ARTIFACT_TARGET_REJECTED")
    bundle_root = Path(bundle).resolve()
    require(not bundle_root.is_relative_to(artifacts.resolve()) and not artifacts.resolve().is_relative_to(bundle_root),
            "RESTORE_TARGET_OVERLAPS_BACKUP")
    kind = manifest["backend"]
    require(backend(database) == kind, "CROSS_DATABASE_RESTORE_UNSUPPORTED")
    if kind == "sqlite":
        path = sqlite_path(database)
        require(not path.exists() and not path.is_symlink(), "RESTORE_TARGET_EXISTS")
        require(not path.is_relative_to(artifacts.resolve()) and not artifacts.resolve().is_relative_to(path), "RESTORE_TARGET_OVERLAP")
        require(not path.resolve().is_relative_to(Path(bundle).resolve()), "RESTORE_TARGET_OVERLAPS_BACKUP")
        if backend(settings.database_url) == "sqlite":
            require(path.resolve() != sqlite_path(settings.database_url).resolve(), "LIVE_DATABASE_TARGET_REJECTED")
    else:
        require(make_url(database).set(password=None) != make_url(settings.database_url).set(password=None), "LIVE_DATABASE_TARGET_REJECTED")
        state = inspect_db(database)
        require(not state["counts"], "RESTORE_DATABASE_NOT_EMPTY")
    artifacts.parent.mkdir(parents=True, exist_ok=True)
    artifacts.mkdir(mode=0o700)
    database_reserved = False
    try:
        if kind == "sqlite":
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
            database_reserved = True
            shutil.copyfile(Path(bundle) / manifest["database_file"], path)
        else:
            pg_command("pg_restore", database, Path(bundle) / manifest["database_file"])
        shutil.copytree(Path(bundle) / "artifacts", artifacts, dirs_exist_ok=True)
        require(inspect_db(database, settings.secret_key) == manifest["state"], "RESTORED_STATE_MISMATCH")
        require(safe_tree(artifacts) == {name[len("artifacts/"):]: value for name, value in manifest["files"].items()
                                        if name.startswith("artifacts/")}, "RESTORED_ARTIFACT_MISMATCH")
        for folder, _, names in os.walk(artifacts):
            os.chmod(folder, 0o700)
            for name in names:
                os.chmod(Path(folder) / name, 0o600)
    except BaseException:
        shutil.rmtree(artifacts)
        if database_reserved:
            path.unlink(missing_ok=True)
        # PostgreSQL may have committed before a later file check failed. Never drop
        # it automatically; operators must discard this isolated target themselves.
        raise
    return manifest


def verify_upgraded_data(url, before):
    projected = inspect_db(url, projection=before["columns"])
    require(all(projected["counts"].get(name) == count for name, count in before["counts"].items()),
            "UPGRADE_ROW_COUNT_CHANGED")
    require(all(projected["table_sha256"].get(name) == value for name, value in before["table_sha256"].items()
                if name != "alembic_version"), "UPGRADE_EXISTING_DATA_CHANGED")


def upgrade(settings, bundle, *, offline=False):
    require(offline, "OFFLINE_CONFIRMATION_REQUIRED")
    manifest = verify(bundle)
    require(manifest["source_id"] == source_id(settings), "BACKUP_SOURCE_MISMATCH")
    require(manifest["key_id"] == key_id(settings), "ENCRYPTION_KEY_MISMATCH")
    state = inspect_db(settings.database_url, settings.secret_key)
    validate_revision(state["revisions"])
    require(state == manifest["state"], "BACKUP_STALE_OR_DATABASE_CHANGED")
    require(not state["busy_tables"], "ACTIVE_OR_UNREVIEWED_WORK_EXISTS")
    expected = {name[len("artifacts/"):]: value for name, value in manifest["files"].items() if name.startswith("artifacts/")}
    artifacts = Path(settings.artifact_dir)
    require((safe_tree(artifacts) if artifacts.exists() else {}) == expected, "BACKUP_STALE_OR_ARTIFACTS_CHANGED")
    migrate(settings.database_url)
    after = inspect_db(settings.database_url)
    from alembic.script import ScriptDirectory

    require(after["revisions"] == sorted(ScriptDirectory(str(ROOT / "alembic")).get_heads()), "UPGRADE_REVISION_MISMATCH")
    verify_upgraded_data(settings.database_url, state)
    require(after["artifact_references"] == state["artifact_references"], "UPGRADE_ARTIFACT_REFERENCES_CHANGED")
    return after


def main():
    parser = argparse.ArgumentParser(description="B17 offline maintenance; output contains codes and counts only")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status")
    for name in ("backup", "verify", "restore", "upgrade"):
        command = commands.add_parser(name)
        command.add_argument("--bundle", required=True)
        if name != "verify":
            command.add_argument("--offline", action="store_true", help="confirm API/workers/beat/integrations stopped and writes drained")
        if name == "restore":
            command.add_argument("--database-path", help="new SQLite file; PostgreSQL target uses TRACECASE_RESTORE_DATABASE_URL")
            command.add_argument("--artifacts", required=True, help="new local artifact directory")
    args = parser.parse_args()
    try:
        from app.config import get_settings

        if args.command == "verify":
            result = verify(args.bundle)["state"]
        else:
            settings = get_settings()
            if args.command == "status":
                result = inspect_db(settings.database_url)
            elif args.command == "backup":
                result = backup(settings, args.bundle, offline=args.offline)["state"]
            elif args.command == "restore":
                database = ("sqlite+aiosqlite:///" + str(Path(args.database_path).absolute())) if args.database_path else os.environ.get("TRACECASE_RESTORE_DATABASE_URL", "")
                require(database, "RESTORE_DATABASE_TARGET_REQUIRED")
                result = restore(settings, args.bundle, database, args.artifacts, offline=args.offline)["state"]
            else:
                result = upgrade(settings, args.bundle, offline=args.offline)
        print(json.dumps({"status": "ok", "command": args.command, "revisions": result["revisions"],
                          "counts": result["counts"], "busy_tables": result["busy_tables"],
                          "unresolved_artifact_references": result["unresolved_artifact_references"]}))
    except MaintenanceError as exc:
        print(json.dumps({"status": "rejected", "code": str(exc)}))
        raise SystemExit(1) from None
    except Exception:
        print(json.dumps({"status": "rejected", "code": "MAINTENANCE_FAILED"}))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
