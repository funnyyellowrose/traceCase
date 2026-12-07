"""Offline workspace preservation, including incomplete legacy evidence references."""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import UTC, datetime
from importlib import metadata
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess

from app import maintenance as m

EXCLUDED_DIRECTORIES = {".venv", "venv", "node_modules", "__pycache__", ".cache", ".pytest_cache", ".ruff_cache"}
SECRET_FILES = {".env", ".mcp-clients.json", ".mcp-local.token"}


def write_json(path, value):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        json.dump(value, stream, ensure_ascii=True, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


def source_files(root, excluded):
    result = {}
    for directory, folders, names in os.walk(root, followlinks=False):
        parent = Path(directory)
        folders[:] = sorted(name for name in folders
                            if name not in EXCLUDED_DIRECTORIES and parent / name not in excluded
                            and parent / name != root / "web" / "dist")
        for name in folders:
            m.require(not (parent / name).is_symlink(), "SOURCE_SYMLINK_REJECTED")
        for name in sorted(names):
            path = parent / name
            if path in excluded or (parent == root and name in SECRET_FILES):
                continue
            info = path.lstat()
            m.require(stat.S_ISREG(info.st_mode), "SOURCE_SPECIAL_FILE_REJECTED")
            result[path.relative_to(root).as_posix()] = {"bytes": info.st_size, "sha256": m.digest(path)}
    return result


def copy_inventory(root, target, inventory):
    target.mkdir(mode=0o700)
    for name in inventory:
        path = target / name
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        shutil.copy2(root / name, path)


def protect(root):
    for directory, _, names in os.walk(root):
        os.chmod(directory, 0o700)
        for name in names:
            path = Path(directory) / name
            executable = bool(path.stat().st_mode & stat.S_IXUSR)
            os.chmod(path, 0o700 if executable else 0o600)


def git_identity(root):
    def read(*arguments):
        value = subprocess.run(["git", "-C", str(root), *arguments], capture_output=True, check=False)
        return value.stdout.decode().strip() if value.returncode == 0 else None
    return {"head": read("rev-parse", "HEAD"), "branch": read("branch", "--show-current")}


def create(root, destination, settings, *, offline=False):
    m.require(offline, "OFFLINE_CONFIRMATION_REQUIRED")
    root, destination = Path(root).resolve(), Path(destination).absolute()
    m.require(not destination.exists() and not destination.is_symlink(), "BASELINE_DESTINATION_EXISTS")
    m.require(not destination.resolve().is_relative_to(root), "BASELINE_INSIDE_WORKSPACE_REJECTED")
    m.require(not settings.s3_endpoint, "EXTERNAL_ARTIFACT_BACKUP_UNSUPPORTED")
    m.require(m.backend(settings.database_url) == "sqlite", "BASELINE_SQLITE_REQUIRED")
    database = m.sqlite_path(settings.database_url).resolve()
    artifacts = Path(settings.artifact_dir).resolve()
    m.require(not artifacts.is_relative_to(destination.resolve()), "BASELINE_TARGET_OVERLAP")
    before = m.inspect_db(settings.database_url, settings.secret_key)
    m.require(not before["busy_tables"], "ACTIVE_OR_UNREVIEWED_WORK_EXISTS")
    omitted = {database, Path(str(database) + "-wal"), Path(str(database) + "-shm"), artifacts}
    inventory = source_files(root, omitted)
    artifact_inventory = m.safe_tree(artifacts) if artifacts.exists() else {}
    missing = sorted(set(before["artifact_references"]) - artifact_inventory.keys())
    destination.mkdir(parents=True, mode=0o700)
    try:
        (destination / "data").mkdir(mode=0o700)
        (destination / "secrets").mkdir(mode=0o700)
        recovery_settings = settings.model_dump(mode="json")
        recovery_settings["TRACECASE_SECRET_KEY"] = recovery_settings.pop("secret_key")
        write_json(destination / "secrets" / "recovery.json", recovery_settings)
        for name in SECRET_FILES:
            path = root / name
            if path.exists():
                m.require(path.is_file() and not path.is_symlink(), "SECRET_FILE_UNSAFE")
                shutil.copy2(path, destination / "secrets" / name)
        copy_inventory(root, destination / "source", inventory)
        copy_inventory(artifacts, destination / "data" / "artifacts", artifact_inventory)
        payload = destination / "data" / "database.sqlite"
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as source:
            with closing(sqlite3.connect(payload)) as target:
                source.backup(target)
                m.require(target.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "DATABASE_INTEGRITY_FAILED")
        copied = m.inspect_db(f"sqlite+aiosqlite:///{payload}", settings.secret_key)
        m.require(copied == before == m.inspect_db(settings.database_url), "SOURCE_CHANGED_DURING_BACKUP")
        m.require(source_files(root, omitted) == inventory, "WORKSPACE_CHANGED_DURING_BACKUP")
        m.require((m.safe_tree(artifacts) if artifacts.exists() else {}) == artifact_inventory,
                  "ARTIFACTS_CHANGED_DURING_BACKUP")
        manifest = {
            "format": "testpilot-workspace-baseline-v1", "created_at": datetime.now(UTC).isoformat(),
            "git": git_identity(root), "source": inventory, "artifacts": artifact_inventory,
            "database_sha256": m.digest(payload), "database_state": before, "key_id": m.key_id(settings),
            "recovery_sha256": m.digest(destination / "secrets" / "recovery.json"),
            "secrets": m.safe_tree(destination / "secrets"),
            "packages": sorted({item.metadata["Name"]: item.version for item in metadata.distributions()}.items()),
            "excluded_rebuildable": sorted(EXCLUDED_DIRECTORIES | {"web/dist"}),
            "limitations": {"unresolved_artifact_references": before["unresolved_artifact_references"],
                            "missing_local_artifacts": missing, "unversioned_database": not before["revisions"],
                            "same_disk_only": True},
        }
        protect(destination)
        write_json(destination / "manifest.json", manifest)
        verify(destination)
        return manifest
    except BaseException:
        # Preserve a failed snapshot for diagnosis, but never publish it as usable.
        (destination / "manifest.json").unlink(missing_ok=True)
        raise


def verify(bundle):
    bundle = Path(bundle).absolute()
    m.require(not bundle.is_symlink(), "SYMLINK_REJECTED")
    try:
        manifest = json.loads((bundle / "manifest.json").read_text())
        m.require(manifest["format"] == "testpilot-workspace-baseline-v1", "BASELINE_FORMAT_UNSUPPORTED")
        m.require(m.safe_tree(bundle / "source") == manifest["source"], "SOURCE_CHECKSUM_MISMATCH")
        m.require(m.safe_tree(bundle / "data" / "artifacts") == manifest["artifacts"], "ARTIFACT_CHECKSUM_MISMATCH")
        m.require(m.safe_tree(bundle / "secrets") == manifest["secrets"], "RECOVERY_CONFIG_CHECKSUM_MISMATCH")
        payload = bundle / "data" / "database.sqlite"
        m.require(m.digest(payload) == manifest["database_sha256"], "DATABASE_CHECKSUM_MISMATCH")
        recovery = bundle / "secrets" / "recovery.json"
        m.require(m.digest(recovery) == manifest["recovery_sha256"], "RECOVERY_CONFIG_CHECKSUM_MISMATCH")
        from app.config import Settings
        settings = Settings(_env_file=None, **json.loads(recovery.read_text()))
        m.require(m.key_id(settings) == manifest["key_id"], "ENCRYPTION_KEY_MISMATCH")
        state = m.inspect_db(f"sqlite+aiosqlite:///{payload}", settings.secret_key)
        m.require(state == manifest["database_state"], "DATABASE_STATE_MISMATCH")
        return manifest
    except (KeyError, TypeError, json.JSONDecodeError, FileNotFoundError):
        raise m.MaintenanceError("BASELINE_INCOMPLETE_OR_INVALID") from None


def restore(bundle, destination):
    bundle, destination = Path(bundle).absolute(), Path(destination).absolute()
    manifest = verify(bundle)
    m.require(not destination.exists() and not destination.is_symlink(), "RESTORE_TARGET_EXISTS")
    m.require(not destination.resolve().is_relative_to(bundle.resolve())
              and not bundle.resolve().is_relative_to(destination.resolve()), "RESTORE_TARGET_OVERLAPS_BACKUP")
    destination.mkdir(parents=True, mode=0o700)
    copy_inventory(bundle / "source", destination / "source", manifest["source"])
    copy_inventory(bundle / "data" / "artifacts", destination / "artifacts", manifest["artifacts"])
    shutil.copy2(bundle / "data" / "database.sqlite", destination / "database.sqlite")
    shutil.copytree(bundle / "secrets", destination / "secrets")
    protect(destination)
    m.require(m.safe_tree(destination / "source") == manifest["source"], "RESTORED_SOURCE_MISMATCH")
    m.require(m.safe_tree(destination / "artifacts") == manifest["artifacts"], "RESTORED_ARTIFACT_MISMATCH")
    from app.config import Settings
    settings = Settings(_env_file=None, **json.loads((destination / "secrets" / "recovery.json").read_text()))
    state = m.inspect_db(f"sqlite+aiosqlite:///{destination / 'database.sqlite'}", settings.secret_key)
    m.require(state == manifest["database_state"], "RESTORED_STATE_MISMATCH")
    return manifest


def main():
    parser = argparse.ArgumentParser(description="A01 offline preservation; never prints configuration values")
    commands = parser.add_subparsers(dest="command", required=True)
    create_parser = commands.add_parser("create")
    create_parser.add_argument("--root", default=str(m.ROOT))
    create_parser.add_argument("--destination", required=True)
    create_parser.add_argument("--offline", action="store_true")
    for name in ("verify", "restore"):
        command = commands.add_parser(name)
        command.add_argument("--bundle", required=True)
        if name == "restore":
            command.add_argument("--destination", required=True)
    args = parser.parse_args()
    try:
        if args.command == "create":
            from app.config import get_settings
            result = create(args.root, args.destination, get_settings(), offline=args.offline)
        elif args.command == "restore":
            result = restore(args.bundle, args.destination)
        else:
            result = verify(args.bundle)
        print(json.dumps({"status": "ok", "command": args.command,
                          "source_files": len(result["source"]), "artifact_files": len(result["artifacts"]),
                          "counts": result["database_state"]["counts"], "limitations": result["limitations"]}))
    except m.MaintenanceError as error:
        print(json.dumps({"status": "rejected", "code": str(error)}))
        raise SystemExit(1) from None
    except Exception as error:
        print(json.dumps({"status": "rejected", "code": type(error).__name__}))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
