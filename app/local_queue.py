"""Local isolated Redis and two workflow workers. Process records never contain secrets."""
import argparse
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time
from urllib.parse import unquote, urlsplit

from app import maintenance as m, workspace_baseline as baseline


def replace_json(path, data):
    temporary = path.with_name(path.name + ".next")
    baseline.write_json(temporary, data)
    temporary.replace(path)


def configure(workspace, port=6381, fixtures=False, *, amqp_url_file=None):
    workspace = Path(workspace).resolve()
    metadata = json.loads((workspace / "workspace.json").read_text())
    m.require(metadata.get("mode") == "workflow", "WORKFLOW_PROFILE_REQUIRED")
    m.require(not (workspace / "process.json").exists() and not (workspace / "queue-processes.json").exists(), "STOP_WORKSPACE_BEFORE_CONFIGURATION")
    m.require(1024 <= port <= 65535, "REDIS_PORT_INVALID")
    profile = json.loads((workspace / "settings.json").read_text())
    url = ""
    if amqp_url_file is not None:
        from app.queue_transport import check_amqp_url
        path = Path(amqp_url_file)
        m.require(path.is_file() and not path.is_symlink() and not path.stat().st_mode & 0o077,
                  "BROKER_URL_FILE_MUST_BE_PRIVATE")
        url = path.read_text().strip()
        check_amqp_url(url)
        metadata_path = workspace / "queue.json"
        if metadata_path.is_file() and json.loads(metadata_path.read_text()).get("requires_reconfiguration"):
            old = urlsplit(profile["delivery_broker_url"])
            new = urlsplit(url)
            m.require(unquote(old.path) != unquote(new.path), "RESTORE_REQUIRES_DISTINCT_VHOST_NAME")
    transport = "rabbitmq" if url else "redis"
    profile.update(enable_delivery_queue=True, delivery_broker_url=url,
                   delivery_redis_url="" if url else f"redis://127.0.0.1:{port}/0",
                   delivery_queue_fixture_enabled=fixtures)
    replace_json(workspace / "settings.json", profile)
    # Coordinators receive only the configuration needed by enabled workflow handlers.
    worker = {key: value for key, value in profile.items() if key.startswith("delivery_") or key in
              {"database_url", "artifact_dir", "local_workflow_only", "app_env"}}
    for name in ("enable_delivery_workflow", "enable_delivery_queue"):
        worker[name] = True
    from app.config import Settings
    for name in Settings.model_fields:
        if name.startswith("enable_") and name not in worker:
            worker[name] = False
    worker.update(gateway_api_key="", admin_password="", TRACECASE_SECRET_KEY="", redis_url="",
                  task_broker_url="", task_result_redis_url="", account_lease_redis_url="")
    # Trusted coordinators decrypt at invocation; browser/parser children receive no settings.
    worker["TRACECASE_SECRET_KEY"] = profile.get(
        "TRACECASE_SECRET_KEY", profile.get("TESTPILOT_SECRET_KEY", profile.get("secret_key", "")))
    for name in ("gateway_base_url", "gateway_api_key", "gateway_model", "gateway_verify_ssl"):
        if profile.get("delivery_generation_enabled") and name in profile:
            worker[name] = profile[name]
    replace_json(workspace / "worker-settings.json", worker)
    replace_json(workspace / "queue.json", {"format": "testpilot-local-queue-v1", "transport": transport, "port": port,
        "fixtures": fixtures, "queues": {"generation": "tp.delivery.generation,tp.delivery.control", "browser": "tp.delivery.browser"}})
    return {"port": port, "transport": transport, "fixtures": fixtures}


def record(process):
    return {"pid": process.pid, "start_ticks": Path(f"/proc/{process.pid}/stat").read_text().split()[21]}


def alive(item):
    proc = Path(f"/proc/{item['pid']}/stat")
    if not proc.exists():
        return False
    fields = proc.read_text().split()
    return fields[2] != "Z" and fields[21] == item["start_ticks"]


def terminate(item, workspace, *, force=False):
    if not alive(item):
        return
    proc = Path(f"/proc/{item['pid']}")
    arguments = (proc / "cmdline").read_bytes().replace(b"\0", b" ")
    environment = (proc / "environ").read_bytes().split(b"\0")
    worker = (b"app.delivery_celery" in arguments and
              any(f"{name}={workspace / 'worker-settings.json'}".encode() in environment
                  for name in ("TRACECASE_SETTINGS_FILE", "TESTPILOT_SETTINGS_FILE")))
    # Redis replaces argv with its listening address after reading the config.
    redis = (Path(os.readlink(proc / "exe")).name == "redis-server"
             and (proc / "cwd").resolve() == (workspace / "redis-data").resolve())
    m.require(worker or redis, "PROCESS_IDENTITY_CHANGED")
    os.kill(item["pid"], signal.SIGKILL if force else signal.SIGTERM)
    for _ in range(100):
        if not alive(item):
            return
        time.sleep(.1)
    raise m.MaintenanceError("QUEUE_PROCESS_STOP_PENDING")


def start_redis(workspace, binary):
    metadata = json.loads((workspace / "queue.json").read_text())
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", metadata["port"]))
        except OSError:
            raise m.MaintenanceError("REDIS_PORT_IN_USE") from None
    data = workspace / "redis-data"
    data.mkdir(mode=0o700, exist_ok=True)
    configuration = workspace / "redis.conf"
    text = (f"bind 127.0.0.1\nport {metadata['port']}\nprotected-mode yes\n"
            f'dir "{data}"\nappendonly yes\nappendfsync everysec\nmaxmemory 256mb\n'
            'maxmemory-policy noeviction\nsave ""\ndaemonize no\n')
    configuration.write_text(text)
    configuration.chmod(0o600)
    with (workspace / "redis.log").open("ab") as log:
        os.chmod(workspace / "redis.log", 0o600)
        process = subprocess.Popen([str(Path(binary).resolve()), str(configuration)], stdout=log, stderr=log, start_new_session=True)
    import redis
    client = redis.Redis(host="127.0.0.1", port=metadata["port"], socket_timeout=1)
    try:
        for _ in range(100):
            if process.poll() is not None:
                raise m.MaintenanceError("REDIS_START_FAILED")
            try:
                if client.ping():
                    return record(process)
            except redis.RedisError:
                pass
            time.sleep(.1)
        raise m.MaintenanceError("REDIS_NOT_READY")
    except BaseException:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)
        raise
    finally:
        client.close()


def start_worker(workspace, name, queues, concurrency=2):
    m.require(type(concurrency) is int and 1 <= concurrency <= 64, "INVALID_WORKER_CONCURRENCY")
    environment = {key: value for key, value in os.environ.items() if key in {"PATH", "LANG", "LC_ALL"}}
    environment.update(TRACECASE_SETTINGS_FILE=str(workspace / "worker-settings.json"), PYTHONUNBUFFERED="1")
    with (workspace / f"worker-{name}.log").open("ab") as log:
        os.chmod(workspace / f"worker-{name}.log", 0o600)
        process = subprocess.Popen([sys.executable, "-m", "celery", "-A", "app.delivery_celery:celery", "worker",
            "--pool=threads", f"--concurrency={concurrency}", "--without-gossip", "--without-mingle", "--without-heartbeat",
            "--loglevel=WARNING", "--hostname", f"{workspace.name}-{name}@%h", "--queues", queues],
            env=environment, cwd=m.ROOT, stdout=log, stderr=log, start_new_session=True)
    return record(process)


def start(workspace, binary=None):
    workspace = Path(workspace).resolve()
    m.require(not (workspace / "queue-processes.json").exists(), "QUEUE_PROCESS_RECORD_EXISTS")
    metadata = json.loads((workspace / "queue.json").read_text())
    m.require(not metadata.get("requires_reconfiguration"), "RESTORE_REQUIRES_DEDICATED_BROKER")
    if metadata.get("transport") == "rabbitmq":
        from kombu import Connection
        url = json.loads((workspace / "worker-settings.json").read_text())["delivery_broker_url"]
        try:
            with Connection(url, connect_timeout=3) as connection:
                connection.connect()
        except Exception:
            raise m.MaintenanceError("AMQP_BROKER_UNAVAILABLE") from None
        processes = {}
    else:
        m.require(bool(binary), "REDIS_BINARY_REQUIRED")
        processes = {"redis": start_redis(workspace, binary)}
    try:
        for name, queues in metadata["queues"].items():
            processes[name] = start_worker(workspace, name, queues, metadata.get("worker_concurrency", 2))
    finally:
        baseline.write_json(workspace / "queue-processes.json", processes)
    return {name: data["pid"] for name, data in processes.items()}


def stop(workspace):
    workspace = Path(workspace).resolve()
    path = workspace / "queue-processes.json"
    processes = json.loads(path.read_text())
    for name in ("generation", "browser", "redis"):
        if name in processes:
            terminate(processes[name], workspace)
    path.unlink()


def rotate_epoch(workspace):
    import asyncio
    import importlib
    workspace = Path(workspace).resolve()
    m.require(not (workspace / "process.json").exists() and not (workspace / "queue-processes.json").exists(),
              "STOP_WORKSPACE_BEFORE_EPOCH_ROTATION")
    # This command runs in its own process, before importing settings or DB modules.
    os.environ["TRACECASE_SETTINGS_FILE"] = str(workspace / "worker-settings.json")
    from app.config import get_settings
    get_settings.cache_clear()
    from app import db, workflow_queue
    importlib.reload(db)
    importlib.reload(workflow_queue)

    async def apply():
        await db.init_db()
        await workflow_queue.initialize()
        async with db.db_session(fenced=False) as session:
            gate = await workflow_queue.gate(session)
            gate.configuration = {**gate.configuration, "paused": True}
            await session.flush()
            gate = await workflow_queue.rotate_epoch(session)
            return {"epoch": gate.epoch, "revision": gate.revision, "paused": True}
    return asyncio.run(apply())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("configure", "start", "stop", "rotate-epoch"))
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--port", type=int, default=6381)
    parser.add_argument("--fixtures", action="store_true")
    parser.add_argument("--redis-server")
    parser.add_argument("--amqp-url-file", help="Private file containing the dedicated workspace AMQP URL")
    args = parser.parse_args()
    try:
        if args.command == "configure":
            result = configure(args.workspace, args.port, args.fixtures, amqp_url_file=args.amqp_url_file)
        elif args.command == "start":
            result = start(args.workspace, args.redis_server)
        elif args.command == "rotate-epoch":
            result = rotate_epoch(args.workspace)
        else:
            stop(args.workspace)
            result = {"stopped": True}
        print(json.dumps(result))
    except m.MaintenanceError as error:
        print(json.dumps({"code": str(error)}))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
