"""Python-owned Pi subprocess bridge; explicit callbacks, no production routing.

Model/tool adapters and authoritative budgets are supplied by the caller. This
module provides transport, durable context boundaries and process cleanup only.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import signal
import time

import psutil

from app.pi_jev_checkpoint import input_digest, load_checkpoint, resume_start, safe_path, save_checkpoint
from app.pi_jev_protocol import (
    FrameDecoder, ProtocolError, ProtocolState, digest, encode_frame, validate_checkpoint, validate_frame,
)

ROOT = Path(__file__).resolve().parents[1]
MAX_JOURNAL_BYTES = 32 * 1024 * 1024
MAX_STDERR_BYTES = 64 * 1024
ALLOWED_ENVIRONMENT = {"PATH", "LANG", "LC_ALL", "TZ"}


class PiRuntimeError(RuntimeError):
    def __init__(self, code, *, outcome="unknown"):
        super().__init__(code)
        self.code, self.outcome = code, outcome


@dataclass
class PiRunResult:
    decision: dict
    journal: str
    checkpoint: str | None
    pid: int
    returncode: int
    cleanup_confirmed: bool
    native_events: list[str]


def _repetition_signature(tool, arguments):
    if tool == "probe.read":
        return digest({"tool": tool, "arguments": arguments})
    # This is the original Choice.model_dump() representation, not the raw
    # candidate binding used to correlate Jev and actual tool requests.
    return digest({"tool": tool, "selector": arguments.get("selector"),
                   "value": arguments.get("value"), "action_id": arguments.get("action_id"),
                   "timeout_ms": arguments.get("timeout_ms", 5000)})


class _Recorder:
    def __init__(self, folder, start, prior=None):
        self.folder = safe_path(folder)
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.journal_path = self.folder / "events.jsonl"
        self.journal = self.journal_path.open("xb")
        self.journal_path.chmod(0o600)
        self.bytes = 0
        self.number = 0
        self.latest = None
        self.latest_safe = None
        p = start["payload"]
        self.record = {
            "version": 1, "purpose": p["purpose"], "run_id": start["run_id"],
            "scope": deepcopy(start["scope"]), "input_sha256": input_digest(start),
            "last_host_seq": 0, "last_worker_seq": 0,
            "messages": deepcopy(p.get("resume_messages", [])), "counters": deepcopy(p["counters"]),
            "observation_sha256": p["observation_sha256"],
            "previous_candidate_sha256": p["previous_candidate_sha256"],
            "call_refs": [], "tool_refs": [], "action_refs": [], "pending_requests": [],
            "reason": "created", "complete": True,
        }
        self.requests = {}
        self.floor = deepcopy(p["counters"])
        self.unknown_usage = False
        previous, repeats = None, 0
        for message in self.record["messages"]:
            calls = [block for block in message["content"] if block["type"] == "toolCall"]
            if message["role"] == "assistant" and len(calls) == 1:
                candidate = _repetition_signature(calls[0]["name"], calls[0]["arguments"])
                repeats = repeats + 1 if candidate == previous else 0
                previous = candidate
        if previous is not None:
            self.record["previous_candidate_sha256"] = previous
            self.record["counters"]["repeats"] = max(self.record["counters"]["repeats"], repeats)
        if prior:
            for name in ("call_refs", "tool_refs", "action_refs"):
                self.record[name] = deepcopy(prior[name])

    def append(self, direction, frame):
        data = json.dumps({"direction": direction, "frame": frame}, ensure_ascii=False,
                          separators=(",", ":"), allow_nan=False).encode("utf-8") + b"\n"
        if self.bytes + len(data) > MAX_JOURNAL_BYTES:
            raise PiRuntimeError("PI_JOURNAL_LIMIT")
        self.journal.write(data)
        self.journal.flush()
        os.fsync(self.journal.fileno())
        self.bytes += len(data)
        self.record["last_host_seq" if direction == "host" else "last_worker_seq"] = frame["seq"]
        kind, payload = frame["kind"], frame["payload"]
        self.record["reason"] = kind
        if kind.endswith("_request"):
            rid = payload["request_id"]
            self.requests[rid] = frame
            self.record["pending_requests"].append(rid)
            if kind == "model_request":
                self.record["messages"] = deepcopy(payload["request"]["messages"])
                self.record["call_refs"].append(rid)
                self.floor["model_calls"] += 1
                self.floor["iterations"] += 1
            elif kind == "jev_request":
                self.record["call_refs"].append(rid)
                self.floor["jev_calls"] += 1
            else:
                self.record["tool_refs"].append(rid)
                self.record["previous_candidate_sha256"] = _repetition_signature(
                    payload["tool"], payload["arguments"])
        elif kind in {"model_result", "tool_result", "jev_result"}:
            rid = payload["request_id"]
            request = self.requests.pop(rid)
            self.record["pending_requests"].remove(rid)
            if kind == "model_result":
                self.record["messages"].append({"role": "assistant", "content": deepcopy(payload["content"])})
                calls = [block for block in payload["content"] if block["type"] == "toolCall"]
                if len(calls) == 1:
                    # Rejected Jev candidates never produce a tool_request, but
                    # they still advance the native repeated-candidate guard.
                    self.record["previous_candidate_sha256"] = _repetition_signature(
                        calls[0]["name"], calls[0]["arguments"])
            elif kind == "tool_result":
                self.record["messages"].append({"role": "toolResult", "tool_call_id": payload["tool_call_id"],
                    "tool_name": payload["tool"], "is_error": payload["is_error"],
                    "content": [{"type": "text", "text": payload["text"]}]})
                self.record["observation_sha256"] = payload["observation_sha256"]
                action = request["payload"]["arguments"].get("action_id")
                if action and payload["step_admitted"]:
                    self.record["action_refs"].append(action)
                if payload["step_admitted"]:
                    self.floor["steps"] += 1
            if kind in {"model_result", "jev_result"}:
                if kind == "jev_result" and payload.get("call_state") == "not_sent":
                    self.floor["jev_calls"] -= 1
                total = payload["usage"]["total_tokens"]
                if total is None and payload.get("call_state") != "not_sent":
                    self.unknown_usage = True
                elif total is not None:
                    self.floor["used_tokens"] += total
        if kind in {"event", "finished"} and payload.get("counters") is not None:
            self.record["counters"] = deepcopy(payload["counters"])
        if kind == "finished":
            self.record["reason"] = "finished:" + payload["status"]
        # Only schema-complete, fully paired boundaries may be resumed. A model
        # response containing a tool call is deliberately saved as incomplete.
        # A host tool result can be durable before Pi has applied its step/token
        # counters. That earlier snapshot is deliberately not a resume boundary.
        synchronized = all(self.record["counters"][key] >= self.floor[key]
                           for key in ("model_calls", "jev_calls", "used_tokens", "steps", "iterations"))
        self.record["complete"] = not self.record["pending_requests"] and synchronized and not self.unknown_usage
        try:
            validate_checkpoint(self.record, require_resumable=True)
        except ProtocolError:
            self.record["complete"] = False
        self.number += 1
        target = self.folder / "checkpoints" / f"{self.number:06d}.json"
        self.latest = save_checkpoint(target, self.record)["path"]
        if self.record["complete"]:
            self.latest_safe = self.latest

    def close(self):
        self.journal.close()


async def _cleanup(process):
    if process is None:
        return True
    members = []
    try:
        root = psutil.Process(process.pid)
        members = [root, *root.children(recursive=True)]
    except psutil.NoSuchProcess:
        pass
    if process.stdin is not None:
        process.stdin.close()
    if process.returncode is None:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(process.wait(), .2)
        except TimeoutError:
            pass
    # The private process group also covers descendants of test workers. A
    # parent exiting does not prove all group members have exited.
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        await asyncio.wait_for(process.wait(), 3)
    except TimeoutError:
        raise PiRuntimeError("PI_PROCESS_CLEANUP_UNCONFIRMED") from None
    def alive(member):
        try:
            return member.is_running() and member.status() != psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            return False
    end = time.monotonic() + 3
    while any(alive(member) for member in members):
        if time.monotonic() >= end:
            raise PiRuntimeError("PI_PROCESS_CLEANUP_UNCONFIRMED")
        await asyncio.sleep(.02)
    return process.returncode is not None


async def run_pi(start, *, model_handler, tool_handler, authorize, audit_dir,
                 jev_handler=None, node_binary=None, worker_path=None, command=None, resume_checkpoint=None):
    """Run one task in one child. Handlers receive a validated request payload.

    Handlers must return the corresponding complete response payload, including
    correlation IDs. ``authorize(scope)`` is mandatory and must return True.
    ``command`` exists for bounded OS fault tests, never comes from model data.
    The returned completed status is an Agent outcome, never a business verdict.
    """
    start = validate_frame(start)
    if start["kind"] != "start" or start["seq"] != 1:
        raise PiRuntimeError("PI_START_REQUIRED", outcome="not_sent")
    deadline_s = (start["payload"]["limits"]["deadline_ms"] - int(time.time() * 1000)) / 1000
    if deadline_s <= 0:
        raise PiRuntimeError("PI_DEADLINE_EXCEEDED", outcome="not_sent")
    deadline = asyncio.get_running_loop().time() + deadline_s
    try:
        async with asyncio.timeout_at(deadline):
            if await authorize(deepcopy(start["scope"])) is not True:
                raise PiRuntimeError("PI_AUTHORIZATION_REJECTED", outcome="not_sent")
    except TimeoutError:
        raise PiRuntimeError("PI_DEADLINE_EXCEEDED", outcome="not_sent") from None
    node = node_binary or shutil.which("node")
    runtime = Path(os.environ.get("TRACECASE_PI_RUNTIME_DIR", ROOT / "agent-runtime"))
    worker = Path(worker_path) if worker_path is not None else runtime / "dist/src/worker.js"
    if command is None:
        if not node or not worker.is_file():
            raise PiRuntimeError("PI_RUNTIME_NOT_BUILT", outcome="not_sent")
        argv = [str(node), str(worker)]
    else:
        argv = list(command)
    prior = None
    if resume_checkpoint is not None and not start["payload"].get("resume_messages"):
        raise PiRuntimeError("PI_RECOVERY_CONTEXT_REQUIRED", outcome="not_sent")
    if start["payload"].get("resume_messages"):
        if resume_checkpoint is None:
            raise PiRuntimeError("PI_RECOVERY_REFERENCE_REQUIRED", outcome="not_sent")
        prior = load_checkpoint(resume_checkpoint, expected_scope=start["scope"],
                                expected_input_sha256=input_digest(start),
                                authoritative_counters=start["payload"]["counters"])
        restored = resume_start(start, resume_checkpoint, authoritative_counters=start["payload"]["counters"])
        if any(restored["payload"][key] != start["payload"].get(key) for key in
               ("resume_messages", "counters", "observation_sha256", "previous_candidate_sha256")):
            raise PiRuntimeError("PI_RECOVERY_CONTEXT_CHANGED", outcome="not_sent")
    recorder = _Recorder(audit_dir, start, prior)
    process = None
    tasks = []
    state = ProtocolState(start["scope"], start["run_id"])
    outgoing = 0
    incoming = asyncio.Queue(maxsize=8)
    native_events = []
    error = None
    decision = None
    cleaned = False
    send_lock = asyncio.Lock()

    async def send(kind, payload):
        nonlocal outgoing
        async with send_lock:
            frame = {"version": start["version"], "run_id": start["run_id"], "seq": outgoing + 1,
                     "scope": start["scope"], "kind": kind, "payload": payload}
            frame = validate_frame(frame)
            state.accept(frame, direction="host")
            recorder.append("host", frame)  # Durable before acknowledging a result.
            process.stdin.write(encode_frame(frame))
            await process.stdin.drain()
            outgoing += 1

    async def receive():
        decoder = FrameDecoder()
        try:
            while chunk := await process.stdout.read(65536):
                for frame in decoder.feed(chunk):
                    state.accept(frame, direction="worker")
                    recorder.append("worker", frame)
                    if frame["kind"] == "event":
                        if len(native_events) >= 10000:
                            raise PiRuntimeError("PI_EVENT_LIMIT")
                        native_events.append(frame["payload"]["name"])
                    else:
                        await incoming.put(frame)
            decoder.finish()
            await incoming.put(None)
        except Exception as exc:
            await incoming.put(exc)

    async def drain_stderr():
        size = 0
        # stderr is not a protocol input and may contain provider diagnostics.
        # Count and drain it, never persist unredacted arbitrary child text.
        while chunk := await process.stderr.read(65536):
            size += len(chunk)
            if size > MAX_STDERR_BYTES:
                await incoming.put(PiRuntimeError("PI_STDERR_LIMIT"))
                return

    try:
        async with asyncio.timeout_at(deadline):
            try:
                process = await asyncio.create_subprocess_exec(*argv,
                    cwd=worker.parent if command is None else ROOT,
                    env={k: v for k, v in os.environ.items() if k in ALLOWED_ENVIRONMENT},
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE, start_new_session=True, limit=2 * 1024 * 1024 + 1)
            except OSError:
                raise PiRuntimeError("PI_PROCESS_START_FAILED", outcome="not_sent") from None
            tasks = [asyncio.create_task(receive()), asyncio.create_task(drain_stderr())]
            await send("start", start["payload"])
            while decision is None:
                frame = await incoming.get()
                if frame is None:
                    raise PiRuntimeError("PI_PROCESS_DISCONNECTED")
                if isinstance(frame, Exception):
                    raise frame
                kind, payload = frame["kind"], frame["payload"]
                if kind == "error":
                    raise PiRuntimeError(payload["code"], outcome=payload["outcome"])
                if await authorize(deepcopy(start["scope"])) is not True:
                    raise PiRuntimeError("PI_AUTHORIZATION_LOST")
                if kind == "finished":
                    decision = payload
                    break
                handlers = {"model_request": (model_handler, "model_result"),
                            "tool_request": (tool_handler, "tool_result"),
                            "jev_request": (jev_handler, "jev_result")}
                if kind not in handlers or handlers[kind][0] is None:
                    raise PiRuntimeError("PI_HANDLER_UNAVAILABLE", outcome="not_sent")
                handler, reply_kind = handlers[kind]
                reply = await handler(deepcopy(payload))
                if await authorize(deepcopy(start["scope"])) is not True:
                    raise PiRuntimeError("PI_AUTHORIZATION_LOST")
                await send(reply_kind, reply)
            # Require EOF after a valid terminal frame; a late frame or nonzero
            # exit invalidates apparent completion instead of being discarded.
            tail = await incoming.get()
            if isinstance(tail, Exception):
                raise tail
            if tail is not None:
                raise PiRuntimeError("PI_LATE_FRAME")
            await process.wait()
            if process.returncode != 0:
                raise PiRuntimeError("PI_PROCESS_EXIT_FAILED")
    except TimeoutError:
        error = PiRuntimeError("PI_DEADLINE_EXCEEDED")
    except asyncio.CancelledError:
        error = asyncio.CancelledError()
        if process is not None and process.returncode is None:
            try:
                await asyncio.wait_for(asyncio.shield(send("cancel", {"reason": "parent_cancelled"})), .2)
            except (Exception, asyncio.CancelledError):
                pass
    except ProtocolError as exc:
        error = PiRuntimeError(str(exc))
    except (BrokenPipeError, ConnectionResetError):
        error = PiRuntimeError("PI_PROCESS_DISCONNECTED")
    except Exception as exc:
        error = exc if isinstance(exc, PiRuntimeError) else PiRuntimeError("PI_HANDLER_OR_RECORD_FAILED")
    finally:
        cleanup_task = asyncio.create_task(_cleanup(process))
        try:
            while True:
                try:
                    cleaned = await asyncio.shield(cleanup_task)
                    break
                except asyncio.CancelledError:
                    # Repeated parent cancellation must not detach the bounded
                    # cleanup task or publish a stale process.json.
                    error = error or asyncio.CancelledError()
                except Exception as exc:
                    error = exc
                    break
        finally:
            for task in tasks:
                task.cancel()
            try:
                await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                recorder.close()
                status = {"pid": process.pid if process else None,
                          "returncode": process.returncode if process else None,
                          "cleanup_confirmed": cleaned,
                          "error": (str(error) or type(error).__name__) if error else None,
                          "checkpoint": recorder.latest,
                          "last_complete_checkpoint": recorder.latest_safe}
                (recorder.folder / "process.json").write_text(json.dumps(status, indent=2) + "\n")
    if error is not None:
        raise error
    return PiRunResult(decision, str(recorder.journal_path), recorder.latest_safe,
                       process.pid, process.returncode, cleaned, native_events)
