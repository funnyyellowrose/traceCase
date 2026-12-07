"""Single-host F01 supervisor. Snapshots and recovery configuration live separately."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import UTC, datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import uuid

from app import maintenance as m, local_queue as queue, local_workspace as api


def now():
    return datetime.now(UTC).isoformat()


def read(path):
    return json.loads(Path(path).read_text())


def write(path, value):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("x") as stream:
            os.chmod(temporary, 0o600)
            json.dump(value, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
        descriptor = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def lock(workspace):
    directory = Path(workspace) / "operations"
    directory.mkdir(mode=0o700, exist_ok=True)
    with (directory / "operation.lock").open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise m.MaintenanceError("OPERATIONS_BUSY") from None
        yield


def name(value):
    m.require(isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,99}", value), "OPERATIONS_NAME_INVALID")
    return value


def configuration(workspace):
    return read(Path(workspace) / "operations/config.json")


def configure(workspace, root, vault, binary, *, interval_s=86400, keep=7, drain_s=60):
    workspace, root, vault = (Path(p).resolve() for p in (workspace, root, vault))
    m.require(60 <= interval_s <= 2592000 and 1 <= keep <= 3650 and 1 <= drain_s <= 300, "OPERATIONS_POLICY_INVALID")
    for a, b in ((root, workspace), (vault, workspace), (root, vault)):
        m.require(not a.is_relative_to(b) and not b.is_relative_to(a), "OPERATIONS_PATH_OVERLAP")
    external = (workspace / "queue.json").is_file() and read(workspace / "queue.json").get("transport") == "rabbitmq"
    m.require((workspace / "workspace.json").is_file() and (external or binary and Path(binary).is_file()), "MANAGED_WORKSPACE_REQUIRED")
    for path in (root, vault, root / "snapshots", root / "restores", workspace / "operations/jobs"):
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.chmod(0o700)
    data = {"format": "testpilot-operations-v1", "root": str(root), "vault": str(vault),
        "redis_binary": str(Path(binary).resolve()) if binary else None, "interval_s": interval_s, "keep": keep,
        "drain_s": drain_s, "enabled": True, "revision": 1}
    m.require(not (workspace / "operations/config.json").exists(), "OPERATIONS_ALREADY_CONFIGURED")
    write(workspace / "operations/config.json", data)
    return data


def gate_pause(workspace, paused):
    with sqlite3.connect(workspace / "testpilot.sqlite", timeout=10) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT configuration FROM workflow_queue_gate WHERE id=1").fetchone()
        m.require(row is not None, "QUEUE_GATE_REQUIRED")
        data = json.loads(row[0])
        previous = data["paused"]
        data["paused"] = paused
        db.execute("UPDATE workflow_queue_gate SET configuration=?, revision=revision+1 WHERE id=1", (json.dumps(data),))
    return previous


def active(workspace):
    with sqlite3.connect(f"file:{workspace / 'testpilot.sqlite'}?mode=ro", uri=True, timeout=10) as db:
        return sum(db.execute(f"SELECT count(*) FROM {table} WHERE state IN ({states})").fetchone()[0]
            for table, states in (("workflow_dispatch", "'running','cancelling'"),
                ("workflow_stage", "'running'"), ("delivery_service_job", "'running'")))


def writers_ready(workspace, api_running, queue_running):
    if api_running:
        path = workspace / "process.json"
        if not path.exists() or not queue.alive(read(path)):
            return False
    if queue_running:
        path = workspace / "queue-processes.json"
        if not path.exists():
            return False
        records = read(path)
        required = ["generation", "browser"]
        if read(workspace / "queue.json").get("transport") != "rabbitmq":
            required.append("redis")
        if not all(key in records and queue.alive(records[key]) for key in required):
            return False
    return True


def recovery_configuration(workspace, cfg):
    profiles = {p: read(workspace / p) for p in ("settings.json", "worker-settings.json", "login.json")}
    encoded = json.dumps(profiles, sort_keys=True).encode()
    identifier = hashlib.sha256(encoded).hexdigest()
    path = Path(cfg["vault"]) / (identifier + ".json")
    if path.exists():
        m.require(read(path) == profiles, "RECOVERY_CONFIG_CHANGED")
    else:
        write(path, profiles)
    return identifier, profiles


def verify(snapshot):
    snapshot = Path(snapshot)
    inventory = m.safe_tree(snapshot)
    m.require("manifest.json" in inventory, "SNAPSHOT_INCOMPLETE")
    manifest = read(snapshot / "manifest.json")
    m.require(manifest.get("format") == "testpilot-consistent-v1", "SNAPSHOT_FORMAT_INVALID")
    m.require({k: v for k, v in inventory.items() if k != "manifest.json"} == manifest["files"], "SNAPSHOT_CHECKSUM_MISMATCH")
    database = snapshot / "testpilot.sqlite"
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as db:
        m.require(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "DATABASE_INTEGRITY_FAILED")
        m.require(not db.execute("PRAGMA foreign_key_check").fetchall(), "DATABASE_REFERENCES_INVALID")
    m.require(m.inspect_db(f"sqlite+aiosqlite:///{database}") == manifest["state"], "SNAPSHOT_STATE_CHANGED")
    return manifest


def backup(workspace, *, reason="manual"):
    workspace = Path(workspace).resolve()
    cfg = configuration(workspace)
    marker = workspace / "operations/maintenance.json"
    with lock(workspace):
        m.require(not marker.exists(), "UNFINISHED_MAINTENANCE_REQUIRES_RECOVERY")
        api_running = (workspace / "process.json").exists()
        queue_running = (workspace / "queue-processes.json").exists()
        previous = None
        identifier = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        staging = Path(cfg["root"]) / "snapshots" / (".incomplete-" + identifier)
        destination = staging.with_name(identifier)
        write(marker, {"since": now(), "snapshot": identifier, "previous_paused": None,
            "api_running": api_running, "queue_running": queue_running})
        try:
            previous = gate_pause(workspace, True)
            write(marker, {**read(marker), "previous_paused": previous})
            deadline = time.monotonic() + cfg["drain_s"]
            while active(workspace):
                m.require(time.monotonic() < deadline, "BACKUP_DRAIN_TIMEOUT")
                time.sleep(.2)
            if api_running:
                api.stop(workspace)
            if queue_running:
                queue.stop(workspace)
            # All managed writers are stopped. Unknown writes remain durable and are never replayed here.
            m.require(not active(workspace), "BACKUP_WRITER_STILL_ACTIVE")
            config_id, profiles = recovery_configuration(workspace, cfg)
            from app.config import Settings
            m.require(bool(profiles["settings.json"].get("TRACECASE_SECRET_KEY", profiles["settings.json"].get("TESTPILOT_SECRET_KEY"))), "RECOVERY_KEY_NOT_EXPLICIT")
            settings = Settings(_env_file=None, **profiles["settings.json"])
            m.require(not settings.s3_endpoint and m.sqlite_path(settings.database_url) == workspace / "testpilot.sqlite"
                and Path(settings.artifact_dir).resolve() == workspace / "artifacts", "LOCAL_WORKSPACE_PATH_REQUIRED")
            state = m.inspect_db(settings.database_url, settings.secret_key)
            artifacts = m.safe_tree(workspace / "artifacts")
            m.require(set(state["artifact_references"]) <= set(artifacts)
                and not state["unresolved_artifact_references"], "REFERENCED_ARTIFACT_MISSING")
            staging.mkdir(mode=0o700)
            with sqlite3.connect(workspace / "testpilot.sqlite") as source, sqlite3.connect(staging / "testpilot.sqlite") as target:
                source.backup(target)
            copy_deadline = time.monotonic() + 300

            def bounded_copy(source, target):
                with open(source, "rb") as reader, open(target, "xb") as writer:
                    while chunk := reader.read(1024 * 1024):
                        m.require(time.monotonic() < copy_deadline, "BACKUP_COPY_TIMEOUT")
                        writer.write(chunk)
                os.chmod(target, 0o600)
                return target

            shutil.copytree(workspace / "artifacts", staging / "artifacts", copy_function=bounded_copy)
            for filename in ("workspace.json", "queue.json"):
                shutil.copyfile(workspace / filename, staging / filename)
                (staging / filename).chmod(0o600)
            m.require(m.safe_tree(staging / "artifacts") == artifacts, "BACKUP_ARTIFACTS_CHANGED")
            m.require(m.inspect_db(settings.database_url) == state, "BACKUP_DATABASE_CHANGED")
            manifest = {"format": "testpilot-consistent-v1", "created_at": now(), "reason": reason,
                "source_workspace": str(workspace), "state": state, "files": m.safe_tree(staging),
                "recovery_config_id": config_id, "key_id": m.key_id(settings), "previous_paused": previous,
                "same_disk_only": True, "automatic_queue_replay": False}
            write(staging / "manifest.json", manifest)
            verify(staging)
            for folder, _, names in os.walk(staging):
                os.chmod(folder, 0o700)
                for filename in names:
                    path = Path(folder) / filename
                    path.chmod(0o600)
                    with path.open("rb") as stream:
                        os.fsync(stream.fileno())
            staging.rename(destination)
            write(workspace / "operations/last-backup.json", {"snapshot": identifier, "at": now(), "state": "verified"})
            return {"snapshot": identifier, "state": "verified", "recovery_config_id": config_id}
        finally:
            # A crash leaves the marker; explicit recovery completes this same sequence.
            if previous is not None:
                gate_pause(workspace, previous)
            if queue_running and not (workspace / "queue-processes.json").exists():
                queue.start(workspace, cfg["redis_binary"])
            if api_running and not (workspace / "process.json").exists():
                api.start(workspace)
            if not writers_ready(workspace, api_running, queue_running):
                gate_pause(workspace, True)
                raise m.MaintenanceError("PROCESS_RECOVERY_INCOMPLETE_MAINTENANCE_RETAINED")
            marker.unlink(missing_ok=True)


def recover(workspace):
    workspace = Path(workspace).resolve()
    with lock(workspace):
        marker = workspace / "operations/maintenance.json"
        data, cfg = read(marker), configuration(workspace)
        # Refuse to invent the old gate value if the initial pause did not finish.
        m.require(type(data.get("previous_paused")) is bool, "MAINTENANCE_GATE_REVIEW_REQUIRED")
        gate_pause(workspace, True)
        if data["queue_running"] and not (workspace / "queue-processes.json").exists():
            queue.start(workspace, cfg["redis_binary"])
        if data["api_running"] and not (workspace / "process.json").exists():
            api.start(workspace)
        m.require(writers_ready(workspace, data["api_running"], data["queue_running"]), "REVIEW_PARTIAL_PROCESS_SET_BEFORE_RECOVERY")
        gate_pause(workspace, data["previous_paused"])
        marker.unlink()
    return {"state": "recovered", "automatic_queue_replay": False}


def restore(workspace, snapshot_id, target_name, *, vault=None):
    workspace = Path(workspace).resolve()
    cfg = configuration(workspace)
    with lock(workspace):
        snapshot = Path(cfg["root"]) / "snapshots" / name(snapshot_id)
        manifest = verify(snapshot)
        config_id = manifest["recovery_config_id"]
        m.require(re.fullmatch("[a-f0-9]{64}", config_id), "RECOVERY_CONFIG_INVALID")
        config_path = Path(vault or cfg["vault"]) / (config_id + ".json")
        m.require(config_path.is_file() and not config_path.is_symlink(), "RECOVERY_CONFIG_MISSING")
        profiles = read(config_path)
        m.require(hashlib.sha256(json.dumps(profiles, sort_keys=True).encode()).hexdigest() == config_id, "RECOVERY_CONFIG_MISMATCH")
        from app.config import Settings
        m.require(bool(profiles["settings.json"].get("TRACECASE_SECRET_KEY", profiles["settings.json"].get("TESTPILOT_SECRET_KEY"))), "RECOVERY_KEY_NOT_EXPLICIT")
        settings = Settings(_env_file=None, **profiles["settings.json"])
        m.require(m.key_id(settings) == manifest["key_id"], "RECOVERY_KEY_MISMATCH")
        m.inspect_db(f"sqlite+aiosqlite:///{snapshot / 'testpilot.sqlite'}", settings.secret_key)
        from cryptography.fernet import Fernet
        with sqlite3.connect(snapshot / "testpilot.sqlite") as connection:
            for (token,) in connection.execute("SELECT credentials FROM execution_target"):
                m.require(isinstance(json.loads(Fernet(settings.secret_key.encode()).decrypt(token.encode())), dict),
                    "RECOVERY_CREDENTIAL_INVALID")
        target = Path(cfg["root"]) / "restores" / name(target_name)
        m.require(not target.exists(), "RESTORE_TARGET_EXISTS")
        target.mkdir(mode=0o700)
        write(target / "restore-state.json", {"state": "incomplete", "snapshot": snapshot_id})
        # Failed targets are deliberately retained and never mistaken for successful restores.
        shutil.copyfile(snapshot / "testpilot.sqlite", target / "testpilot.sqlite")
        (target / "testpilot.sqlite").chmod(0o600)
        shutil.copytree(snapshot / "artifacts", target / "artifacts")
        for filename in ("workspace.json", "queue.json"):
            metadata = read(snapshot / filename)
            if filename == "queue.json" and metadata.get("transport") == "rabbitmq":
                metadata["requires_reconfiguration"] = True
            write(target / filename, metadata)
        for filename, profile in profiles.items():
            encoded = json.dumps(profile).replace(manifest["source_workspace"], str(target))
            profile = json.loads(encoded)
            if filename in {"settings.json", "worker-settings.json"}:
                profile["delivery_operations_workspace"] = ""
            write(target / filename, profile)
        (target / "locks").mkdir(mode=0o700, exist_ok=True)
        state = m.inspect_db(f"sqlite+aiosqlite:///{target / 'testpilot.sqlite'}", settings.secret_key)
        m.require(state == manifest["state"], "RESTORE_DATABASE_CHANGED")
        expected = {k[len("artifacts/"):]: v for k, v in manifest["files"].items() if k.startswith("artifacts/")}
        m.require(m.safe_tree(target / "artifacts") == expected, "RESTORE_ARTIFACTS_CHANGED")
        result = subprocess.run([sys.executable, "-m", "app.local_queue", "rotate-epoch", "--workspace", str(target)],
            capture_output=True, timeout=60)
        m.require(result.returncode == 0, "RESTORE_EPOCH_ROTATION_FAILED")
        rotation = json.loads(result.stdout)
        write(target / "restore-state.json", {"state": "verified", "snapshot": snapshot_id,
            "paused": True, "epoch": rotation["epoch"], "automatic_queue_replay": False})
        return {"state": "verified", "target": target.name, "paused": True, "epoch": rotation["epoch"]}


def inventory(workspace):
    cfg = configuration(workspace)
    rows = []
    for path in sorted((Path(cfg["root"]) / "snapshots").iterdir()):
        if path.name.startswith("."):
            rows.append({"id": path.name, "state": "incomplete"})
            continue
        try:
            manifest = verify(path)
            rows.append({"id": path.name, "state": "verified", "created_at": manifest["created_at"],
                "reason": manifest["reason"], "recovery_config_id": manifest["recovery_config_id"],
                "bytes": sum(v["bytes"] for v in manifest["files"].values())})
        except (ValueError, OSError, KeyError):
            rows.append({"id": path.name, "state": "invalid"})
    return rows


def retention_preview(workspace):
    cfg = configuration(workspace)
    rows = inventory(workspace)
    valid = [r for r in rows if r["state"] == "verified"]
    remove = [r["id"] for r in valid[:-cfg["keep"]]]
    content = {"inventory": rows, "keep": cfg["keep"], "remove": remove}
    return {**content, "fingerprint": hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest(),
        "vault_pruning_enabled": False}


def prune(workspace, fingerprint):
    with lock(workspace):
        preview = retention_preview(workspace)
        m.require(preview["fingerprint"] == fingerprint, "RETENTION_PREVIEW_CHANGED")
        root = Path(configuration(workspace)["root"]) / "snapshots"
        for identifier in preview["remove"]:
            verify(root / identifier)
            shutil.rmtree(root / identifier)
        return {"removed": preview["remove"], "vault_pruned": False}


def request(workspace, action, *, actor, **arguments):
    m.require(action in {"backup", "restore", "prune"}, "OPERATIONS_ACTION_INVALID")
    path = Path(workspace) / "operations"
    jobs = list((path / "jobs").glob("*.json"))
    m.require(sum(read(p)["state"] in {"queued", "running"} for p in jobs) < 10, "OPERATIONS_QUEUE_FULL")
    identifier = uuid.uuid4().hex
    write(path / "jobs" / (identifier + ".json"), {"id": identifier, "action": action, "arguments": arguments,
        "actor": actor, "state": "queued", "created_at": now()})
    return {"id": identifier, "state": "queued"}


def tick(workspace):
    cfg = configuration(workspace)
    path = Path(workspace) / "operations"
    last = read(path / "last-backup.json") if (path / "last-backup.json").exists() else None
    jobs = sorted((path / "jobs").glob("*.json"), key=lambda p: read(p)["created_at"])
    queued = [p for p in jobs if read(p)["state"] == "queued"]
    scheduled = cfg["enabled"] and (not last or (datetime.now(UTC) - datetime.fromisoformat(last["at"])).total_seconds() >= cfg["interval_s"])
    if not queued and scheduled:
        request(workspace, "backup", actor="system:daily", reason="daily")
        return
    if not queued:
        return
    job_path = queued[0]
    job = read(job_path)
    write(job_path, {**job, "state": "running", "started_at": now()})
    try:
        action, arguments = job["action"], job["arguments"]
        if action == "backup":
            result = backup(workspace, reason=arguments.get("reason", "manual"))
        elif action == "restore":
            result = restore(workspace, arguments["snapshot_id"], arguments["target_name"])
        else:
            result = prune(workspace, arguments["fingerprint"])
        write(job_path, {**read(job_path), "state": "completed", "finished_at": now(), "result": result})
    except Exception as error:
        code = str(error) if isinstance(error, m.MaintenanceError) else type(error).__name__
        write(job_path, {**read(job_path), "state": "failed", "finished_at": now(), "code": code})
        # Failed daily jobs use a bounded retry window, without claiming a valid snapshot.
        if job["actor"] == "system:daily":
            write(path / "last-backup.json", {"at": now(), "state": "failed", "code": code})


def serve(workspace):
    workspace = Path(workspace).resolve()
    with (workspace / "operations/supervisor.lock").open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for path in (workspace / "operations/jobs").glob("*.json"):
            data = read(path)
            if data["state"] == "running":
                write(path, {**data, "state": "interrupted", "code": "SUPERVISOR_RESTARTED_REVIEW_REQUIRED"})
        while True:
            write(workspace / "operations/heartbeat.json", {"at": now(), "pid": os.getpid()})
            if not (workspace / "operations/maintenance.json").exists():
                tick(workspace)
            time.sleep(2)


def start(workspace):
    workspace = Path(workspace).resolve()
    record = workspace / "operations/process.json"
    m.require(not record.exists(), "OPERATIONS_PROCESS_RECORD_EXISTS")
    with (workspace / "operations/supervisor.log").open("ab") as log:
        os.chmod(log.name, 0o600)
        process = subprocess.Popen([sys.executable, "-m", "app.operations", "serve", "--workspace", str(workspace)],
            cwd=m.ROOT, stdout=log, stderr=log, start_new_session=True)
    write(record, queue.record(process))
    return {"pid": process.pid}


def stop(workspace):
    workspace = Path(workspace).resolve()
    with lock(workspace):
        record = workspace / "operations/process.json"
        data = read(record)
        if queue.alive(data):
            arguments = Path(f"/proc/{data['pid']}/cmdline").read_bytes().split(b"\0")
            m.require(b"app.operations" in arguments and str(workspace).encode() in arguments, "PROCESS_IDENTITY_CHANGED")
            os.kill(data["pid"], signal.SIGTERM)
        record.unlink()
    return {"state": "stopped"}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("configure", "backup", "restore", "verify", "preview", "recover", "start", "stop", "serve", "tick"))
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--vault", type=Path)
    parser.add_argument("--redis-server")
    parser.add_argument("--snapshot")
    parser.add_argument("--target")
    args = parser.parse_args()
    try:
        if args.command == "configure":
            result = configure(args.workspace, args.root, args.vault, args.redis_server)
        elif args.command == "restore":
            result = restore(args.workspace, args.snapshot, args.target, vault=args.vault)
        elif args.command == "verify":
            verify(Path(configuration(args.workspace)["root"]) / "snapshots" / name(args.snapshot))
            result = {"state": "verified"}
        elif args.command == "preview":
            result = retention_preview(args.workspace)
        else:
            result = globals()[args.command](args.workspace)
        print(json.dumps(result))
    except m.MaintenanceError as error:
        print(json.dumps({"code": str(error)}))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
