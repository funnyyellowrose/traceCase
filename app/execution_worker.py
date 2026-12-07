"""Private C04 worker. Credentials arrive through stdin, events through a private FD."""
import asyncio
from dataclasses import asdict
import json
import os
import signal
import sys
import threading


def guard_parent(life_fd):
    parent_pid = os.getppid()
    def guardian():
        # EOF means the parent died/disconnected, even when Python's event loop is stuck.
        os.read(life_fd, 1)
        os.killpg(os.getpgrp(), signal.SIGKILL)
    threading.Thread(target=guardian, daemon=True, name="parent-liveness").start()
    if os.getppid() != parent_pid:
        os.killpg(os.getpgrp(), signal.SIGKILL)


def main():
    event_fd, life_fd = int(sys.argv[1]), int(sys.argv[2])
    guard_parent(life_fd)
    request = json.loads(sys.stdin.read())
    for key, value in request["settings"].items():
        os.environ[key.upper()] = json.dumps(value) if isinstance(value, (dict, list)) else str(value)
    os.environ["ENABLE_EXECUTION_PROCESS"] = "false"
    seq = 0
    def send(event, data):
        nonlocal seq
        seq += 1
        raw = (json.dumps({"identity": request["identity"], "seq": seq, "event": event, "data": data}, ensure_ascii=False) + "\n").encode()
        if len(raw) > 2 * 1024 * 1024:
            raise RuntimeError("bounded_ipc_frame_exceeded")
        view = memoryview(raw)
        while view:
            view = view[os.write(event_fd, view):]

    async def work():
        from app import telemetry, recovery
        from app.llm import LLMConfig, pin_llm_config
        from app.redaction import install_log_redaction, redact, secret_scope, session_secrets
        from app.executor import CaseSpec, _execute_case, _capture_session
        cfg = LLMConfig(**request["model"])
        install_log_redaction()
        recovery.ownership.set(request["ownership"])
        info = request.get("trace")
        if info:
            scope = telemetry.Scope(info["id"], info["run_id"], info["case_id"], origin=info["origin"])
            telemetry.current.set(scope)
            telemetry.parent.set(info["parent"])
            telemetry.attempt.set(tuple(info["attempt"]))
            telemetry.ipc_publish.set(lambda data: send("trace", redact(data)))
        async def step(steps):
            if steps:
                send("step", redact(steps[-1]))
        payload = request["payload"]
        secrets = [cfg.api_key, payload.get("login_username"), payload.get("login_password"),
                   payload.get("username"), payload.get("password"),
                   *session_secrets(payload.get("login_state"))]
        with pin_llm_config(cfg), secret_scope(*secrets):
            if request["kind"] == "execute":
                result = await _execute_case(CaseSpec(**payload), on_step=step)
                send("result", redact(asdict(result)))
            elif request["kind"] == "capture":
                result = await _capture_session(**payload)
                send("result", result)
            else:
                raise ValueError("unknown_worker_operation")
    try:
        asyncio.run(work())
    except BaseException:
        send("error", {"code": "EXECUTION_PROCESS_CHILD_ERROR"})


if __name__ == "__main__":
    main()
