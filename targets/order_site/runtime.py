"""Standalone release, lifecycle and offline recovery tools for the target only."""

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request

from . import domain as d
from .service import runtime_versions, source_inventory


def write(path, value):
    with open(path, "x", opener=lambda p, flags: os.open(p, flags, 0o600)) as stream:
        json.dump(value, stream, ensure_ascii=True, indent=2)
        stream.flush()
        os.fsync(stream.fileno())


def initialize(workspace, port, behavior="standard", roles=None, account_copies=1):
    if not 1024 <= port <= 65535:
        raise ValueError("INVALID_PORT")
    if type(account_copies) is not int or not 1 <= account_copies <= 3:
        raise ValueError("INVALID_ACCOUNT_COPIES")
    roles = d.PERMISSIONS if roles is None else roles
    allowed = set(d.PERMISSIONS["admin"])
    if (
        not isinstance(roles, dict)
        or not 1 <= len(roles) <= 12
        or any(
            not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", role)
            or not isinstance(permissions, list)
            or any(not isinstance(p, str) or p not in allowed for p in permissions)
            or "read" not in permissions
            for role, permissions in roles.items()
        )
    ):
        raise ValueError("INVALID_ROLE_CONFIGURATION")
    preparation_role = next(
        (role for role, values in roles.items() if set(values) == allowed), None
    )
    if preparation_role is None:
        raise ValueError("PREPARATION_ROLE_REQUIRED")
    workspace = Path(workspace).absolute()
    workspace.mkdir(parents=True, mode=0o700)
    root = Path(__file__).parent
    config = {
        "format": "order-target-v1",
        "source": source_inventory(root),
        "runtime": runtime_versions(),
        "behavior": behavior,
        "roles": roles,
        "preparation_role": preparation_role,
        "schema_version": d.SCHEMA,
        "seed_version": d.SEED,
        "requirements_version": d.RULES,
    }
    config["build_id"] = d.digest(config)
    config.update(
        port=port,
        preparation_key=secrets.token_urlsafe(32),
        verification_key=secrets.token_urlsafe(32),
    )
    if behavior not in {"standard", "reservation-variant", "access-variant", *[f"v{i:02}" for i in range(1, 9)]}:
        raise ValueError("UNKNOWN_BUILD")
    accounts = [
        {"username": role if index == 0 else f"{role}-{index + 1}", "role": role, "password": secrets.token_urlsafe(16)}
        for role in config["roles"]
        for index in range(account_copies)
    ]
    release = workspace / "release" / "targets" / "order_site"
    release.mkdir(parents=True)
    for name in config["source"]:
        target = release / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / name, target)
    shutil.copy2(root.parent / "__init__.py", release.parent / "__init__.py")
    write(workspace / "config.json", config)
    write(workspace / "accounts.json", accounts)
    d.initialize(workspace / "orders.sqlite", accounts)
    os.chmod(workspace / "orders.sqlite", 0o600)
    return {
        "workspace": str(workspace),
        "build_id": config["build_id"],
        "port": port,
        "requirements_status": "draft",
    }


def process_ticks(pid):
    try:
        raw = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return None if raw[0] == "Z" else raw[19]
    except (FileNotFoundError, ProcessLookupError):
        return None


def running(workspace):
    path = workspace / "process.json"
    if not path.exists():
        return None
    record = json.loads(path.read_text())
    return record if process_ticks(record["pid"]) == record["start_ticks"] else None


@contextmanager
def exclusive(workspace):
    with (workspace / ".lifecycle.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("TARGET_RUNNING: stop before offline maintenance") from None
        yield


def start(workspace):
    workspace = Path(workspace).resolve()
    with exclusive(workspace):
        if running(workspace):
            raise RuntimeError("TARGET_ALREADY_RUNNING")
        config = json.loads((workspace / "config.json").read_text())
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(("127.0.0.1", config["port"]))
        for name in ("process.json",):
            if (workspace / name).exists():
                (workspace / name).rename(workspace / (name + "." + str(time.time_ns())))
        log = workspace / f"server-{time.time_ns()}.log"
        env = {k: os.environ[k] for k in ("PATH", "LANG", "TZ") if k in os.environ}
        env["ORDER_SITE_WORKSPACE"] = str(workspace)
        with log.open("xb") as stream:
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "targets.order_site.service:app_factory",
                    "--factory",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(config["port"]),
                    "--no-access-log",
                ],
                cwd=workspace / "release",
                env=env,
                stdout=stream,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        ticks = process_ticks(process.pid)
        if ticks is None:
            raise RuntimeError("TARGET_START_FAILED")
        write(
            workspace / "process.json",
            {
                "pid": process.pid,
                "start_ticks": ticks,
                "log": str(log),
                "build_id": config["build_id"],
                "port": config["port"],
            },
        )
    # Release the exclusive lock before waiting for the server's shared lock.
    for _ in range(120):
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{config['port']}/health", timeout=0.3
            ) as response:
                if json.load(response)["build_id"] == config["build_id"]:
                    return {"url": f"http://127.0.0.1:{config['port']}", "pid": process.pid}
        except (OSError, KeyError, ValueError):
            pass
        if process.poll() is not None:
            raise RuntimeError(f"TARGET_START_FAILED: {log}")
        time.sleep(0.1)
    stop(workspace)
    raise RuntimeError(f"TARGET_START_TIMEOUT: {log}")


def stop(workspace):
    workspace = Path(workspace).resolve()
    record = running(workspace)
    if not record:
        return {"stopped": True, "already_stopped": True}
    os.killpg(record["pid"], signal.SIGTERM)
    for _ in range(150):
        if not running(workspace):
            return {"stopped": True}
        time.sleep(0.1)
    raise RuntimeError("TARGET_STOP_TIMEOUT: no reset or backup permitted")


def inventory(root):
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file() and "__pycache__" not in p.parts
    }


def backup(workspace, destination):
    workspace, destination = Path(workspace).resolve(), Path(destination).absolute()
    if destination.exists() or destination.is_relative_to(workspace):
        raise ValueError("BACKUP_DESTINATION_UNSAFE")
    with exclusive(workspace):
        if running(workspace):
            raise RuntimeError("TARGET_RUNNING")
        _backup_locked(workspace, destination)
    return {"backup": str(destination), "files": len(inventory(destination))}


def _backup_locked(workspace, destination):
    destination.mkdir(parents=True, mode=0o700)
    shutil.copytree(
        workspace / "release", destination / "release", ignore=shutil.ignore_patterns("__pycache__")
    )
    for name in ("config.json", "accounts.json"):
        shutil.copy2(workspace / name, destination / name)
    with sqlite3.connect(f"file:{workspace / 'orders.sqlite'}?mode=ro", uri=True) as source:
        with sqlite3.connect(destination / "orders.sqlite") as target:
            source.backup(target)
            if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise RuntimeError("DATABASE_INTEGRITY_FAILED")
    os.chmod(destination / "orders.sqlite", 0o600)
    write(
        destination / "manifest.json",
        {"format": "order-backup-v1", "created_at": d.now(), "files": inventory(destination)},
    )


def restore(bundle, destination, port):
    bundle, destination = Path(bundle).resolve(), Path(destination).absolute()
    manifest = json.loads((bundle / "manifest.json").read_text())
    actual = inventory(bundle)
    actual.pop("manifest.json", None)
    if manifest["format"] != "order-backup-v1" or actual != manifest["files"]:
        raise ValueError("BACKUP_CHECKSUM_MISMATCH")
    if not 1024 <= port <= 65535:
        raise ValueError("INVALID_PORT")
    destination.mkdir(parents=True, mode=0o700)
    for name in ("release",):
        shutil.copytree(bundle / name, destination / name)
    for name in ("accounts.json", "orders.sqlite"):
        shutil.copy2(bundle / name, destination / name)
    config = json.loads((bundle / "config.json").read_text())
    config["port"] = port
    write(destination / "config.json", config)
    write(
        destination / "restore.json",
        {"bundle": str(bundle), "restored_at": d.now(), "build_id": config["build_id"]},
    )
    return {"workspace": str(destination), "build_id": config["build_id"], "port": port}


def reset(workspace, destination):
    workspace = Path(workspace).resolve()
    destination = Path(destination).absolute()
    if destination.exists() or destination.is_relative_to(workspace):
        raise ValueError("BACKUP_DESTINATION_UNSAFE")
    with exclusive(workspace):
        if running(workspace):
            raise RuntimeError("TARGET_RUNNING")
        _backup_locked(workspace, destination)
        with d.transaction(workspace / "orders.sqlite") as db:
            for table in (
                "sessions",
                "audit",
                "requests",
                "lines",
                "orders",
                "products",
                "customers",
            ):
                db.execute(f"DELETE FROM {table}")
            db.execute("UPDATE metadata SET value=CAST(value AS INTEGER)+1 WHERE key='generation'")
            d.seed(db, "demo")
    return {"reset": True, "preserved_backup": str(destination)}


def main():
    parser = argparse.ArgumentParser(
        description="Independent local order target (draft business baseline)"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "start", "stop", "backup", "restore", "reset"):
        item = commands.add_parser(name)
        item.add_argument("--workspace", required=True)
        if name in {"init", "restore"}:
            item.add_argument("--port", type=int, required=True)
        if name == "init":
            item.add_argument(
                "--behavior",
                choices=["standard", "reservation-variant", "access-variant"],
                default="standard",
            )
            item.add_argument(
                "--roles-file",
                help="Target-owned JSON permission map; never changes platform roles",
            )
        if name in {"backup", "reset"}:
            item.add_argument("--destination", required=True)
        if name == "restore":
            item.add_argument("--bundle", required=True)
    args = parser.parse_args()
    if args.command == "init":
        roles = json.loads(Path(args.roles_file).read_text()) if args.roles_file else None
        result = initialize(args.workspace, args.port, args.behavior, roles=roles)
    elif args.command == "start":
        result = start(args.workspace)
    elif args.command == "stop":
        result = stop(args.workspace)
    elif args.command == "backup":
        result = backup(args.workspace, args.destination)
    elif args.command == "restore":
        result = restore(args.bundle, args.workspace, args.port)
    else:
        result = reset(args.workspace, args.destination)
    print(json.dumps(result, ensure_ascii=True))
