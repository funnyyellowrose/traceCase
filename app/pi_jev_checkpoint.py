"""Bounded, immutable Pi working-context records. Never authorizes business replay."""
from __future__ import annotations

from copy import deepcopy
import json
import os
from pathlib import Path

from app.pi_jev_protocol import digest, validate_checkpoint, validate_frame

MAX_CHECKPOINT_BYTES = 2 * 1024 * 1024
BUDGET_FIELDS = ("model_calls", "jev_calls", "used_tokens", "reserved_tokens", "steps", "iterations",
                 "repeats", "unchanged")


class CheckpointError(ValueError):
    pass


def safe_path(value):
    path = Path(value).absolute()
    if ".." in path.parts or any(p.is_symlink() for p in (path, *path.parents)):
        raise CheckpointError("CHECKPOINT_PATH_UNSAFE")
    return path


def input_digest(start):
    """Freeze task inputs; mutable transport cursors/context are separate fields."""
    payload = deepcopy(start["payload"])
    for name in ("counters", "observation_sha256", "previous_candidate_sha256", "resume_messages"):
        payload.pop(name, None)
    return digest({"scope": start["scope"], "payload": payload})


def save_checkpoint(path, record):
    record = validate_checkpoint(record)
    envelope = {"record": record, "sha256": digest(record)}
    data = json.dumps(envelope, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(data) > MAX_CHECKPOINT_BYTES:
        raise CheckpointError("CHECKPOINT_TOO_LARGE")
    path = safe_path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    return {"path": str(path), "sha256": envelope["sha256"]}


def load_checkpoint(path, *, expected_scope=None, expected_input_sha256=None,
                    authoritative_counters=None, require_resumable=True):
    path = safe_path(path)
    if not path.is_file() or path.stat().st_size > MAX_CHECKPOINT_BYTES:
        raise CheckpointError("CHECKPOINT_MISSING_OR_TOO_LARGE")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or set(value) != {"record", "sha256"}:
            raise CheckpointError("CHECKPOINT_ENVELOPE_INVALID")
        record = validate_checkpoint(value["record"], require_resumable=require_resumable)
        if value["sha256"] != digest(record):
            raise CheckpointError("CHECKPOINT_HASH_MISMATCH")
    except (OSError, UnicodeError, ValueError, KeyError, TypeError) as error:
        if isinstance(error, CheckpointError):
            raise
        raise CheckpointError("CHECKPOINT_INVALID_OR_INCOMPLETE") from None
    if expected_scope is not None and record["scope"] != expected_scope:
        raise CheckpointError("CHECKPOINT_SCOPE_CHANGED")
    if expected_input_sha256 is not None and record["input_sha256"] != expected_input_sha256:
        raise CheckpointError("CHECKPOINT_INPUT_CHANGED")
    if authoritative_counters is not None and any(
        record["counters"][name] != authoritative_counters.get(name) for name in BUDGET_FIELDS
    ):
        raise CheckpointError("CHECKPOINT_BUDGET_CHANGED")
    return record


def resume_start(start, path, *, authoritative_counters):
    """Prepare a new transport only; caller must reauthorize and assess side effects.

    PM04 supports matching-scope technical contexts. Actual ownership handoff and
    website recovery remain subject to the existing state machine in PM11.
    """
    start = validate_frame(start)
    if start["kind"] != "start" or start["seq"] != 1:
        raise CheckpointError("CHECKPOINT_START_REQUIRED")
    record = load_checkpoint(path, expected_scope=start["scope"],
                             expected_input_sha256=input_digest(start),
                             authoritative_counters=authoritative_counters)
    messages = record["messages"]
    if not messages or messages[-1]["role"] not in {"user", "toolResult"}:
        raise CheckpointError("CHECKPOINT_NOT_AT_CONTINUATION_BOUNDARY")
    if record["purpose"] == "operation" and (
        record["tool_refs"] or record["action_refs"] or record["reason"] == "finished:completed"
    ):
        raise CheckpointError("CHECKPOINT_BUSINESS_RECOVERY_REQUIRED")
    result = deepcopy(start)
    result["payload"].update(
        resume_messages=record["messages"], counters=record["counters"],
        observation_sha256=record["observation_sha256"],
        previous_candidate_sha256=record["previous_candidate_sha256"],
    )
    return validate_frame(result)
