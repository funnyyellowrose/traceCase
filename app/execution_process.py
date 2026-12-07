"""C04 parent-owned control plane and bounded, capability-bound child IPC."""
from __future__ import annotations

import asyncio
from dataclasses import asdict
import json
import os
import signal
import sys
import time
from types import SimpleNamespace
import uuid

import psutil

from app.config import get_settings
from app.execution_timeline import emit

MAX_FRAME = 2 * 1024 * 1024
WORKER_COMMAND = (sys.executable, "-m", "app.execution_worker")


class ProcessExecutionError(Exception):
    pass


def alive(process):
    try:
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


class ProcessBrowser:
    """A real process resource registered in B05/B07/B11 cleanup ownership."""
    browser_profile = SimpleNamespace(user_data_dir=None)

    def __init__(self, process):
        self.process = process
        self.root = psutil.Process(process.pid)
        self._local_browser_watchdog = SimpleNamespace(_subprocess=self.root)
        self.children = {}
        self.stopped = False

    def discover(self):
        try:
            for child in self.root.children(recursive=True):
                self.children[(child.pid, child.create_time())] = child
        except psutil.NoSuchProcess:
            pass

    async def kill(self):
        if self.stopped:
            return
        self.discover()
        emit("process_cleanup_start", worker_pid=self.process.pid, children=[p.pid for p in self.children.values()])
        # All browser-use 0.13.14 browser children inherit this private process group.
        members = [p for p in [self.root, *self.children.values()] if alive(p)]
        if members:
            try:
                os.killpg(self.process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            await asyncio.sleep(.2)
        for p in [self.root, *self.children.values()]:
            if alive(p):
                try:
                    p.kill()
                except psutil.NoSuchProcess:
                    pass
        try:
            await asyncio.wait_for(self.process.wait(), 3)
        except TimeoutError:
            raise ProcessExecutionError("EXECUTION_PROCESS_CLEANUP_UNCONFIRMED") from None
        await asyncio.to_thread(psutil.wait_procs, list(self.children.values()), timeout=3)
        if any(alive(p) for p in [self.root, *self.children.values()]):
            raise ProcessExecutionError("EXECUTION_PROCESS_CLEANUP_UNCONFIRMED")
        self.stopped = True
        emit("process_cleanup_confirmed", worker_pid=self.process.pid)


async def run_child(kind, payload, *, timeout_s, on_step=None, should_abort=None):
    from app import cancellation, recovery, telemetry
    from app.browser_quota import track_browser
    from app.llm import llm_config
    from app.redaction import redact

    cfg = await llm_config()
    identity = uuid.uuid4().hex
    scope = telemetry.current.get()
    read_fd, write_fd = os.pipe()
    life_read, life_write = os.pipe()
    env = {k: v for k, v in os.environ.items() if k in {
        "PATH", "HOME", "LANG", "LC_ALL", "PLAYWRIGHT_BROWSERS_PATH", "EXECUTION_TIMELINE_DIR"}}
    env.update(PYTHONUNBUFFERED="1", ANONYMIZED_TELEMETRY="false", BROWSER_USE_TELEMETRY="false")
    process = None
    resource = None
    reader = asyncio.StreamReader(limit=MAX_FRAME)
    transport = None
    trace_last = {}
    steps = []
    request = {"version": 1, "identity": identity, "kind": kind, "payload": payload,
               "settings": get_settings().model_dump(mode="json"), "model": asdict(cfg),
               "ownership": recovery.ownership.get(),
               "trace": {"id": scope.id, "run_id": scope.run_id, "case_id": scope.case_id,
                         "origin": scope.origin, "parent": telemetry.parent.get(),
                         "attempt": telemetry.attempt.get()} if scope else None}
    try:
        try:
            process = await asyncio.create_subprocess_exec(*WORKER_COMMAND,
                str(write_fd), str(life_read), stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                env=env, cwd=os.path.dirname(os.path.dirname(__file__)),
                pass_fds=(write_fd, life_read), start_new_session=True)
        except OSError:
            raise ProcessExecutionError("EXECUTION_PROCESS_CHILD_ERROR") from None
        resource = ProcessBrowser(process)
        track_browser(resource)
        emit("process_started", worker_pid=process.pid, execution_id=identity, mode=kind)
        os.close(write_fd)
        write_fd = None
        os.close(life_read)
        life_read = None
        pipe = os.fdopen(read_fd, "rb", buffering=0)
        read_fd = None
        try:
            transport, _ = await asyncio.get_running_loop().connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), pipe)
        except BaseException:
            pipe.close()
            raise
        process.stdin.write(json.dumps(request, ensure_ascii=False).encode())
        try:
            await asyncio.wait_for(process.stdin.drain(), 20)
        except (TimeoutError, BrokenPipeError, ConnectionResetError):
            raise ProcessExecutionError("EXECUTION_PROCESS_IPC_LOST") from None
        process.stdin.close()
        deadline = time.monotonic() + timeout_s + 20
        seq = 0
        pending = asyncio.create_task(reader.readline())
        try:
            while True:
                await cancellation.checkpoint()
                if should_abort and await should_abort():
                    raise asyncio.CancelledError()
                resource.discover()
                if time.monotonic() >= deadline:
                    raise ProcessExecutionError("EXECUTION_PROCESS_TIMEOUT")
                done, _ = await asyncio.wait([pending], timeout=.2)
                if not done:
                    continue
                try:
                    raw = await pending
                except (ValueError, asyncio.LimitOverrunError):
                    raise ProcessExecutionError("EXECUTION_PROCESS_PROTOCOL_INVALID") from None
                if not raw:
                    raise ProcessExecutionError("EXECUTION_PROCESS_IPC_LOST")
                if len(raw) > MAX_FRAME:
                    raise ProcessExecutionError("EXECUTION_PROCESS_PROTOCOL_INVALID")
                try:
                    message = json.loads(raw)
                except ValueError:
                    raise ProcessExecutionError("EXECUTION_PROCESS_PROTOCOL_INVALID") from None
                if not isinstance(message, dict) or message.get("identity") != identity or message.get("seq") != seq + 1:
                    raise ProcessExecutionError("EXECUTION_PROCESS_PROTOCOL_INVALID")
                seq += 1
                event, data = message.get("event"), message.get("data")
                if event not in {"step", "trace", "result", "error"} or (event != "result" and not isinstance(data, dict)):
                    raise ProcessExecutionError("EXECUTION_PROCESS_PROTOCOL_INVALID")
                if event == "step":
                    steps.append(redact(data))
                    if on_step:
                        await on_step(list(steps))
                elif event == "trace" and scope:
                    # Merge cumulative child counters as deltas, keeping parent spans.
                    for source, target in (("model_requests", "requests"), ("usage_unknown_requests", "usage_unknown"),
                        ("known_input_tokens", "input_tokens"), ("known_output_tokens", "output_tokens"),
                        ("cost_unknown_requests", "cost_unknown")):
                        value = data.get(source, 0)
                        setattr(scope, target, getattr(scope, target) + value - trace_last.get(source, 0))
                    known = {s["id"]: s for s in scope.spans}
                    for child_span in data.get("spans", []):
                        if child_span["id"] in known:
                            known[child_span["id"]].update(child_span)
                        elif len(scope.spans) < get_settings().telemetry_max_spans:
                            scope.spans.append(child_span)
                        else:
                            scope.dropped += 1
                    scope.degraded = scope.degraded or data.get("degraded", False)
                    scope.dropped += max(0, data.get("dropped_spans", 0) - trace_last.get("dropped_spans", 0))
                    from decimal import Decimal
                    for currency, amount in data.get("known_costs", {}).items():
                        scope.costs[currency] = scope.costs.get(currency, Decimal(0)) + Decimal(amount) - Decimal(trace_last.get("known_costs", {}).get(currency, "0"))
                    trace_last = data
                elif event == "result":
                    if (kind == "execute" and not isinstance(data, dict)) or (kind == "capture" and not isinstance(data, str)):
                        raise ProcessExecutionError("EXECUTION_PROCESS_PROTOCOL_INVALID")
                    await cancellation.checkpoint()
                    if recovery.ownership.get():
                        from app.db import db_session
                        async with db_session():
                            pass
                    return data
                elif event == "error":
                    raise ProcessExecutionError("EXECUTION_PROCESS_CHILD_ERROR")
                else:
                    raise ProcessExecutionError("EXECUTION_PROCESS_PROTOCOL_INVALID")
                pending = asyncio.create_task(reader.readline())
        finally:
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
    finally:
        # Cleanup failure propagates; outer quota/account/cancellation supervision keeps
        # the lease quarantined until a later explicit confirmation.
        try:
            if resource:
                await resource.kill()
        finally:
            if transport:
                transport.close()
            for fd in (read_fd, write_fd, life_read, life_write):
                if fd is not None:
                    os.close(fd)


async def execute(spec, on_step=None, should_abort=None):
    from app.executor import ResultSpec
    from app.diagnosis import build_diagnosis
    from app.verdicts import decision

    try:
        value = await run_child("execute", asdict(spec), timeout_s=spec.timeout_s or get_settings().case_timeout_s,
                                on_step=on_step, should_abort=should_abort)
        return ResultSpec(**value)
    except (ProcessExecutionError, ValueError, TypeError) as exc:
        from app.telemetry import current
        if current.get():
            current.get().degraded = True
        code = str(exc) if isinstance(exc, ProcessExecutionError) else "EXECUTION_PROCESS_PROTOCOL_INVALID"
        result = ResultSpec(case_id=spec.case_id, error=code, resource_failed=True,
                            verdict=decision("execution_error", code))
        result.diagnosis = build_diagnosis(result, code=code, phase="execution")
        return result
