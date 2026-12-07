"""C04 opt-in bounded lifecycle diagnostics. Runtime metadata only; no task content."""
from __future__ import annotations

import asyncio
import atexit
import json
import os
from pathlib import Path
import queue
import sys
import threading
import time

_sink = None


class Sink:
    def __init__(self, root):
        path = Path(root)
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.file = os.open(path / f"timeline-{os.getpid()}.jsonl", os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
        self.queue = queue.Queue(maxsize=20000)
        self.dropped = 0
        self.thread = threading.Thread(target=self.write, daemon=True, name="execution-timeline")
        self.thread.start()
        atexit.register(self.close)

    def write(self):
        while True:
            item = self.queue.get()
            try:
                if item is None:
                    return
                os.write(self.file, (json.dumps(item, separators=(",", ":")) + "\n").encode())
            except OSError:
                self.dropped += 1
            finally:
                self.queue.task_done()

    def close(self):
        if self.thread.is_alive():
            try:
                self.queue.put_nowait(None)
            except queue.Full:
                return
            self.thread.join(timeout=3)


def emit(kind, **fields):
    global _sink
    root = os.environ.get("EXECUTION_TIMELINE_DIR")
    if not root:
        return
    try:
        if _sink is None:
            _sink = Sink(root)
        _sink.queue.put_nowait({"kind": kind, "pid": os.getpid(), "mono_ns": time.monotonic_ns(),
                               "wall_ns": time.time_ns(), **fields})
    except (OSError, queue.Full):
        if _sink:
            _sink.dropped += 1


async def monitor_loop(stop):
    """A sampling thread sees Python stacks even while the asyncio loop is blocked."""
    loop_thread = threading.get_ident()
    last_tick = [time.monotonic()]

    def sample():
        while not stop.wait(.5):
            lag = time.monotonic() - last_tick[0]
            if lag > 1:
                frame = sys._current_frames().get(loop_thread)
                stack = []
                while frame and len(stack) < 20:
                    stack.append({"file": os.path.basename(frame.f_code.co_filename),
                                  "function": frame.f_code.co_name, "line": frame.f_lineno})
                    frame = frame.f_back
                emit("loop_blocked_stack", lag_ms=round(lag * 1000, 3), stack=stack)

    thread = threading.Thread(target=sample, daemon=True, name="loop-stack-sampler")
    thread.start()
    try:
        while True:
            due = time.monotonic() + .2
            await asyncio.sleep(.2)
            now = time.monotonic()
            emit("loop_tick", lag_ms=round(max(0, now - due) * 1000, 3))
            last_tick[0] = now
    finally:
        stop.set()
