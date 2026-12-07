"""Versioned, bounded Pi IPC data. No database, configuration, or provider imports.

Pydantic is the schema source; TypeScript consumes its checked-in JSON Schema.
This protocol validates transport claims, never grants business authorization.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

VERSION = 3
MAX_FRAME = 2 * 1024 * 1024  # Includes the terminating LF, measured as UTF-8 bytes.
MAX_SAFE_INTEGER = 2**53 - 1
SCHEMA_ID = "urn:testpilot:pi-jev:protocol:v3"
OPERATION_TOOLS = ("observe", "click", "fill", "select", "wait", "attempt", "done")
HOST_KINDS = frozenset({"start", "cancel", "model_result", "tool_result", "jev_result"})
WORKER_KINDS = frozenset({"model_request", "tool_request", "jev_request", "event", "finished", "error"})
Id = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")]
Hash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Count = Annotated[int, Field(strict=True, ge=0, le=MAX_SAFE_INTEGER)]
Positive = Annotated[int, Field(strict=True, ge=1, le=MAX_SAFE_INTEGER)]
Text = Annotated[str, Field(max_length=32768)]
ToolName = Literal["observe", "click", "fill", "select", "wait", "attempt", "done", "probe.read"]
Purpose = Literal["operation", "analysis", "protocol_probe"]
DecisionMode = Literal["pi_only", "pi_jev"]


class ProtocolError(ValueError):
    """Stable redacted code; invalid payloads are never embedded in exceptions."""


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class WorkflowScope(Strict):
    profile: Literal["workflow_operation"]
    project_id: Positive
    workflow_id: Id
    stage_id: Id
    attempt: Positive
    owner: Id
    contract_sha256: Hash
    runtime_sha256: Hash


class AnalysisScope(Strict):
    profile: Literal["fault_analysis"]
    project_id: Positive
    result_id: Positive
    version: Literal[1, 2]
    expected_revision: Count
    request_id: Id
    evidence_sha256: Hash
    runtime_sha256: Hash


Scope = Annotated[Union[WorkflowScope, AnalysisScope], Field(discriminator="profile")]


class ModelIdentity(Strict):
    provider: Id
    model: Annotated[str, Field(min_length=1, max_length=200)]
    api: Id
    configuration_sha256: Hash


class Counters(Strict):
    model_calls: Count
    jev_calls: Count
    used_tokens: Count
    reserved_tokens: Count
    steps: Count
    iterations: Count
    repeats: Count
    unchanged: Count


class Limits(Strict):
    max_calls: Annotated[int, Field(strict=True, ge=1, le=1000)]
    max_tokens: Annotated[int, Field(strict=True, ge=1, le=10000000)]
    max_steps: Annotated[int, Field(strict=True, ge=1, le=10000)]
    max_iterations: Annotated[int, Field(strict=True, ge=1, le=10000)]
    max_output_tokens: Annotated[int, Field(strict=True, ge=1, le=100000)]
    max_jev_calls: Annotated[int, Field(strict=True, ge=0, le=1000)]
    deadline_ms: Positive


class ToolArguments(Strict):
    selector: Annotated[str, Field(min_length=1, max_length=1000)] | None = None
    value: Annotated[str, Field(max_length=2000)] | None = None
    action_id: Annotated[str, Field(min_length=1, max_length=100)] | None = None
    timeout_ms: Annotated[int, Field(strict=True, ge=100, le=10000)] | None = None


class TextBlock(Strict):
    type: Literal["text"]
    text: Text


class ToolCall(Strict):
    type: Literal["toolCall"]
    id: Id
    # Unknown native calls must reach Pi's rejection path, never a real tool.
    name: Id
    arguments: ToolArguments


Content = Annotated[Union[TextBlock, ToolCall], Field(discriminator="type")]


class NativeMessage(Strict):
    role: Literal["user", "assistant", "toolResult"]
    content: Annotated[list[Content], Field(max_length=32)]
    tool_call_id: Id | None = None
    tool_name: Id | None = None
    is_error: bool | None = None


class ToolDefinition(Strict):
    name: ToolName
    description: Annotated[str, Field(min_length=1, max_length=2000)]
    parameters: dict


class RequestSnapshot(Strict):
    model: ModelIdentity
    system_prompt: Text
    messages: Annotated[list[NativeMessage], Field(max_length=128)]
    tools: Annotated[list[ToolDefinition], Field(max_length=8)]
    max_output_tokens: Annotated[int, Field(strict=True, ge=1, le=100000)]


class JevPolicy(Strict):
    model: ModelIdentity
    policy_version: Literal["tool_task_fit_v1"]
    confidence_milli: Annotated[int, Field(strict=True, ge=0, le=1000)]
    probability_milli: Annotated[int, Field(strict=True, ge=0, le=1000)]
    max_output_tokens: Annotated[int, Field(strict=True, ge=1, le=100000)]


class StartPayload(Strict):
    purpose: Purpose
    model: ModelIdentity
    prompt: Text
    tools: Annotated[list[ToolName], Field(max_length=8)]
    limits: Limits
    counters: Counters
    approved_action_ids: Annotated[list[Id], Field(max_length=200)]
    observation_sha256: Hash
    previous_candidate_sha256: Hash | None
    resume_messages: Annotated[list[NativeMessage], Field(max_length=128)] = Field(default_factory=list)
    jev: JevPolicy | None = None
    decision_mode: DecisionMode | None = None


class CancelPayload(Strict):
    reason: Annotated[str, Field(min_length=1, max_length=1000)]


class Usage(Strict):
    input_tokens: Count | None
    output_tokens: Count | None
    total_tokens: Count | None


class ModelRequestPayload(Strict):
    request_id: Id
    request: RequestSnapshot
    snapshot_sha256: Hash


class ModelResultPayload(Strict):
    request_id: Id
    model: ModelIdentity
    content: Annotated[list[Content], Field(max_length=32)]
    stop_reason: Literal["stop", "tool_use", "error", "aborted"]
    usage: Usage
    error_code: Id | None = None


class ToolRequestPayload(Strict):
    request_id: Id
    tool_call_id: Id
    tool: ToolName
    arguments: ToolArguments
    observation_sha256: Hash
    candidate_sha256: Hash


class ToolResultPayload(Strict):
    request_id: Id
    tool_call_id: Id
    tool: ToolName
    is_error: bool
    text: Text
    observation_sha256: Hash
    all_actions_observed: bool
    step_admitted: bool


class Candidate(Strict):
    tool: ToolName
    arguments: ToolArguments


class JevRequestPayload(Strict):
    request_id: Id
    question_version: Literal["tool_task_fit_v1"]
    model: ModelIdentity
    candidate_sha256: Hash
    observation_sha256: Hash
    task_intent: Text
    candidate: Candidate


class JevResultPayload(Strict):
    request_id: Id
    question_version: Literal["tool_task_fit_v1"]
    model: ModelIdentity
    candidate_sha256: Hash
    observation_sha256: Hash
    decision: Literal["matches", "mismatches", "unknown"]
    confidence: Annotated[float, Field(strict=True, ge=0, le=1)] | None
    probability: Annotated[float, Field(strict=True, ge=0, le=1)] | None
    status: Literal["ok", "degraded"]
    degraded_reason: Id | None
    usage: Usage
    call_state: Literal["not_sent", "settled", "unknown"] | None = None
    reserved_tokens: Count | None = None


class EventPayload(Strict):
    name: Id
    detail: Annotated[str, Field(max_length=2000)] = ""
    counters: Counters | None = None


class FinishedPayload(Strict):
    status: Literal["completed", "cancelled", "limit_reached", "failed"]
    reason: Annotated[str, Field(min_length=1, max_length=1000)]
    counters: Counters
    all_actions_observed: bool
    business_verdict: Literal["not_evaluated"]


class ErrorPayload(Strict):
    code: Id
    message: Annotated[str, Field(max_length=1000)] = ""
    retryable: bool
    outcome: Literal["not_sent", "unknown", "rejected"]
    request_id: Id | None = None


class FrameBase(Strict):
    version: Literal[1, 2, 3]
    run_id: Id
    seq: Positive
    scope: Scope


class StartFrame(FrameBase):
    kind: Literal["start"]
    payload: StartPayload
    # Keep the exported schema version-sensitive as well as validate_frame().
    # Legacy frames cannot silently carry the new field, even when validated
    # through JSON Schema without this module's semantic checks.
    model_config = ConfigDict(json_schema_extra={"allOf": [{
        "if": {"properties": {"version": {"const": 3}}},
        "then": {"properties": {"payload": {
            "required": ["decision_mode", "jev"],
            "properties": {"decision_mode": {"enum": ["pi_only", "pi_jev"]}},
            "allOf": [{
                "if": {"properties": {"decision_mode": {"const": "pi_only"}}},
                "then": {"properties": {"jev": {"type": "null"}}},
                "else": {"properties": {"jev": {"not": {"type": "null"}}}},
            }],
        }}},
        "else": {"properties": {"payload": {"not": {"required": ["decision_mode"]}}}},
    }]})


class CancelFrame(FrameBase):
    kind: Literal["cancel"]
    payload: CancelPayload


class ModelRequestFrame(FrameBase):
    kind: Literal["model_request"]
    payload: ModelRequestPayload


class ModelResultFrame(FrameBase):
    kind: Literal["model_result"]
    payload: ModelResultPayload


class ToolRequestFrame(FrameBase):
    kind: Literal["tool_request"]
    payload: ToolRequestPayload


class ToolResultFrame(FrameBase):
    kind: Literal["tool_result"]
    payload: ToolResultPayload


class JevRequestFrame(FrameBase):
    kind: Literal["jev_request"]
    payload: JevRequestPayload


class JevResultFrame(FrameBase):
    kind: Literal["jev_result"]
    payload: JevResultPayload


class EventFrame(FrameBase):
    kind: Literal["event"]
    payload: EventPayload


class FinishedFrame(FrameBase):
    kind: Literal["finished"]
    payload: FinishedPayload


class ErrorFrame(FrameBase):
    kind: Literal["error"]
    payload: ErrorPayload


Frame = Annotated[Union[StartFrame, CancelFrame, ModelRequestFrame, ModelResultFrame,
                       ToolRequestFrame, ToolResultFrame, JevRequestFrame, JevResultFrame,
                       EventFrame, FinishedFrame, ErrorFrame], Field(discriminator="kind")]
FRAME_ADAPTER = TypeAdapter(Frame)


class Checkpoint(Strict):
    version: Literal[1]
    purpose: Purpose
    run_id: Id
    scope: Scope
    input_sha256: Hash
    last_host_seq: Count
    last_worker_seq: Count
    messages: Annotated[list[NativeMessage], Field(max_length=128)]
    counters: Counters
    observation_sha256: Hash
    previous_candidate_sha256: Hash | None
    call_refs: Annotated[list[Id], Field(max_length=1000)]
    tool_refs: Annotated[list[Id], Field(max_length=10000)]
    action_refs: Annotated[list[Id], Field(max_length=10000)]
    pending_requests: Annotated[list[Id], Field(max_length=4)]
    reason: Annotated[str, Field(min_length=1, max_length=1000)]
    complete: bool


def _require(condition, code):
    if not condition:
        raise ProtocolError(code)


def _normalize(value, *, path=(), fractional=frozenset(), depth=0):
    _require(depth <= 40, "PROTOCOL_NESTING_LIMIT")
    if value is None or type(value) is bool:
        return value
    if type(value) is str:
        try:
            value.encode("utf-8")
        except UnicodeError:
            raise ProtocolError("PROTOCOL_UTF8_INVALID") from None
        return value
    if type(value) in {int, float}:
        _require(abs(value) <= MAX_SAFE_INTEGER and (type(value) is int or math.isfinite(value)),
                 "PROTOCOL_NUMBER_INVALID")
        if type(value) is float and not value.is_integer():
            _require(path in fractional, "PROTOCOL_INTEGER_REQUIRED")
            return value
        return int(value)
    if type(value) is list:
        return [_normalize(item, path=(*path, index), fractional=fractional, depth=depth + 1)
                for index, item in enumerate(value)]
    if type(value) is dict:
        _require(all(type(key) is str for key in value), "PROTOCOL_KEY_INVALID")
        return {_normalize(key): _normalize(item, path=(*path, key), fractional=fractional, depth=depth + 1)
                for key, item in value.items()}
    raise ProtocolError("PROTOCOL_JSON_TYPE_INVALID")


def canonical_json(value):
    """Integer-only canonical JSON, recursively sorted by UTF-16 code units."""
    value = _normalize(value)

    def ordered(item):
        if isinstance(item, dict):
            return {key: ordered(item[key]) for key in sorted(item, key=lambda s: s.encode("utf-16-be"))}
        if isinstance(item, list):
            return [ordered(v) for v in item]
        return item

    return json.dumps(ordered(value), ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _profile(scope, purpose):
    expected = "fault_analysis" if purpose == "analysis" else "workflow_operation"
    _require(scope["profile"] == expected, "PROTOCOL_PURPOSE_SCOPE_MISMATCH")


def _messages(messages, *, require_complete=True):
    pending = {}
    seen = set()
    for message in messages:
        role = message["role"]
        calls = [v for v in message["content"] if v["type"] == "toolCall"]
        _require(role == "assistant" or not calls, "PROTOCOL_TOOL_CALL_ROLE")
        _require(len(calls) <= 1, "PROTOCOL_MULTIPLE_TOOLS")
        if role == "toolResult":
            identity = message.get("tool_call_id")
            _require(identity in pending and pending[identity] == message.get("tool_name")
                     and type(message.get("is_error")) is bool, "PROTOCOL_TOOL_RESULT_UNPAIRED")
            pending.pop(identity)
        else:
            _require(not pending, "PROTOCOL_TOOL_RESULT_MISSING")
            _require(not any(message.get(key) is not None for key in ("tool_call_id", "tool_name", "is_error")),
                     "PROTOCOL_TOOL_RESULT_FIELDS")
        for call in calls:
            _require(call["id"] not in seen, "PROTOCOL_TOOL_CALL_DUPLICATE")
            pending[call["id"]] = call["name"]
            seen.add(call["id"])
    if require_complete:
        _require(not pending, "PROTOCOL_TOOL_RESULT_MISSING")


def _candidate(tool, arguments):
    if tool in {"click", "fill", "select", "wait"}:
        _require(isinstance(arguments.get("selector"), str) and bool(arguments["selector"].strip()),
                 "PROTOCOL_SELECTOR_REQUIRED")
    if tool in {"fill", "select"}:
        _require(type(arguments.get("value")) is str, "PROTOCOL_VALUE_REQUIRED")
    if tool == "attempt":
        _require(bool(arguments.get("action_id")), "PROTOCOL_ACTION_REQUIRED")
    if tool == "probe.read":
        _require(not arguments, "PROTOCOL_PROBE_ARGUMENTS")


def _usage(usage):
    values = [usage[k] for k in ("input_tokens", "output_tokens", "total_tokens")]
    if all(v is not None for v in values):
        _require(values[0] + values[1] == values[2], "PROTOCOL_USAGE_MISMATCH")


def validate_frame(value):
    fractional = {("payload", "confidence"), ("payload", "probability")} if (
        isinstance(value, dict) and value.get("kind") == "jev_result") else frozenset()
    data = _normalize(value, fractional=fractional)
    try:
        FRAME_ADAPTER.validate_python(data)
    except ValidationError:
        raise ProtocolError("PROTOCOL_SCHEMA_INVALID") from None
    _require(type(data["version"]) is int, "PROTOCOL_SCHEMA_INVALID")
    if data["scope"]["profile"] == "fault_analysis":
        _require(type(data["scope"]["version"]) is int, "PROTOCOL_SCHEMA_INVALID")
    kind, payload = data["kind"], data["payload"]
    if kind == "start":
        _require(data["version"] >= 2 or "jev" not in payload, "PROTOCOL_VERSION_FEATURE_INVALID")
        _require(data["version"] == 1 or "jev" in payload, "PROTOCOL_V2_CONFIGURATION_REQUIRED")
        _require(data["version"] != 2 or payload["purpose"] != "operation" or payload.get("jev") is not None,
                 "PROTOCOL_JEV_CONFIGURATION_REQUIRED")
        if data["version"] == 3:
            _require(payload.get("decision_mode") in {"pi_only", "pi_jev"}, "PROTOCOL_DECISION_MODE_REQUIRED")
            _require((payload["decision_mode"] == "pi_only") == (payload["jev"] is None),
                     "PROTOCOL_DECISION_MODE_JEV_MISMATCH")
        else:
            _require("decision_mode" not in payload, "PROTOCOL_VERSION_FEATURE_INVALID")
        _require(payload.get("jev") is None or payload["purpose"] in {"operation", "protocol_probe"},
                 "PROTOCOL_JEV_SCOPE_INVALID")
        _profile(data["scope"], payload["purpose"])
        _messages(payload.get("resume_messages", []))
        allowed = set(OPERATION_TOOLS) if payload["purpose"] == "operation" else (
            {"probe.read"} if payload["purpose"] == "protocol_probe" else set())
        _require(len(set(payload["tools"])) == len(payload["tools"]) and set(payload["tools"]) <= allowed,
                 "PROTOCOL_TOOL_SCOPE_INVALID")
        _require(len(set(payload["approved_action_ids"])) == len(payload["approved_action_ids"]),
                 "PROTOCOL_ACTION_DUPLICATE")
        _require(payload["purpose"] == "operation" or not payload["approved_action_ids"],
                 "PROTOCOL_ACTION_SCOPE_INVALID")
        c, lim = payload["counters"], payload["limits"]
        _require(c["model_calls"] + c["jev_calls"] <= lim["max_calls"]
                 and c["used_tokens"] + c["reserved_tokens"] <= lim["max_tokens"]
                 and c["steps"] <= lim["max_steps"] and c["iterations"] <= lim["max_iterations"]
                 and c["jev_calls"] <= lim["max_jev_calls"] <= lim["max_calls"], "PROTOCOL_COUNTERS_EXHAUSTED")
        _require(c["repeats"] == 0 or payload["previous_candidate_sha256"] is not None,
                 "PROTOCOL_PREVIOUS_CANDIDATE_REQUIRED")
    elif kind == "model_request":
        _messages(payload["request"]["messages"])
        names = [t["name"] for t in payload["request"]["tools"]]
        _require(len(names) == len(set(names)), "PROTOCOL_TOOL_DUPLICATE")
        _require(digest(payload["request"]) == payload["snapshot_sha256"], "PROTOCOL_SNAPSHOT_HASH_MISMATCH")
    elif kind == "model_result":
        calls = [v for v in payload["content"] if v["type"] == "toolCall"]
        _require(len(calls) <= 1, "PROTOCOL_MULTIPLE_TOOLS")
        _require(bool(calls) == (payload["stop_reason"] == "tool_use"), "PROTOCOL_STOP_REASON_MISMATCH")
        _usage(payload["usage"])
    elif kind == "tool_request":
        _candidate(payload["tool"], payload["arguments"])
        _require(digest({"tool": payload["tool"], "arguments": payload["arguments"]}) == payload["candidate_sha256"],
                 "PROTOCOL_CANDIDATE_HASH_MISMATCH")
    elif kind == "jev_request":
        _candidate(payload["candidate"]["tool"], payload["candidate"]["arguments"])
        _require(digest(payload["candidate"]) == payload["candidate_sha256"], "PROTOCOL_CANDIDATE_HASH_MISMATCH")
    elif kind == "jev_result":
        if data["version"] >= 2:
            _require(payload.get("call_state") is not None and payload.get("reserved_tokens") is not None,
                     "PROTOCOL_JEV_ACCOUNTING_REQUIRED")
            call_state = payload["call_state"]
            if call_state == "not_sent":
                _require(payload["status"] == "degraded" and payload["degraded_reason"] == "budget_not_sent"
                         and payload["reserved_tokens"] == 0
                         and all(v is None for v in payload["usage"].values()), "PROTOCOL_FALSE_NOT_SENT")
            elif call_state == "settled":
                _require(all(v is not None for v in payload["usage"].values()) and payload["reserved_tokens"] == 0
                         and payload["degraded_reason"] != "budget_not_sent",
                         "PROTOCOL_JEV_ACCOUNTING_INVALID")
            else:
                _require(payload["reserved_tokens"] > 0 and payload["status"] == "degraded"
                         and all(v is None for v in payload["usage"].values())
                         and payload["degraded_reason"] != "budget_not_sent",
                         "PROTOCOL_JEV_ACCOUNTING_INVALID")
        else:
            _require("call_state" not in payload and "reserved_tokens" not in payload,
                     "PROTOCOL_VERSION_FEATURE_INVALID")
        _require((payload["status"] == "degraded") == (payload["degraded_reason"] is not None),
                 "PROTOCOL_DEGRADED_REASON_INVALID")
        _require(payload["status"] != "degraded" or payload["decision"] == "unknown", "PROTOCOL_FALSE_MATCH")
        _usage(payload["usage"])
    encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    _require(len(encoded) + 1 <= MAX_FRAME, "PROTOCOL_FRAME_TOO_LARGE")
    return data


def validate_checkpoint(value, *, require_resumable=False):
    data = _normalize(value)
    try:
        Checkpoint.model_validate(data)
    except ValidationError:
        raise ProtocolError("PROTOCOL_CHECKPOINT_INVALID") from None
    _require(type(data["version"]) is int, "PROTOCOL_CHECKPOINT_INVALID")
    if data["scope"]["profile"] == "fault_analysis":
        _require(type(data["scope"]["version"]) is int, "PROTOCOL_CHECKPOINT_INVALID")
    _profile(data["scope"], data["purpose"])
    _messages(data["messages"], require_complete=data["complete"] or require_resumable)
    if require_resumable:
        _require(data["complete"] and not data["pending_requests"], "PROTOCOL_CHECKPOINT_NOT_RESUMABLE")
    for key in ("call_refs", "tool_refs", "action_refs", "pending_requests"):
        _require(len(data[key]) == len(set(data[key])), "PROTOCOL_CHECKPOINT_DUPLICATE_REFERENCE")
    _require(not data["complete"] or not data["pending_requests"], "PROTOCOL_CHECKPOINT_BOUNDARY_INVALID")
    _require(data["counters"]["repeats"] == 0 or data["previous_candidate_sha256"] is not None,
             "PROTOCOL_PREVIOUS_CANDIDATE_REQUIRED")
    _require(len(canonical_json(data).encode()) <= MAX_FRAME, "PROTOCOL_CHECKPOINT_TOO_LARGE")
    return data


def encode_frame(value):
    data = validate_frame(value)
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8") + b"\n"


class FrameDecoder:
    def __init__(self):
        self.buffer = bytearray()
        self.failed = False

    def feed(self, chunk):
        _require(not self.failed and isinstance(chunk, (bytes, bytearray)), "PROTOCOL_DECODER_INVALID")
        self.buffer.extend(chunk)
        frames = []
        try:
            while b"\n" in self.buffer:
                end = self.buffer.index(10)
                _require(end + 1 <= MAX_FRAME, "PROTOCOL_FRAME_TOO_LARGE")
                raw = bytes(self.buffer[:end])
                del self.buffer[:end + 1]
                try:
                    value = json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeError):
                    raise ProtocolError("PROTOCOL_JSON_INVALID") from None
                frames.append(validate_frame(value))
            _require(len(self.buffer) < MAX_FRAME, "PROTOCOL_FRAME_TOO_LARGE")
        except ProtocolError:
            self.failed = True
            raise
        return frames

    def finish(self):
        _require(not self.failed and not self.buffer, "PROTOCOL_PARTIAL_FRAME")


class ProtocolState:
    """One task, both directions; admission must call accept before send/dispatch."""

    def __init__(self, scope, run_id):
        self.scope, self.run_id = deepcopy(scope), run_id
        self.sequences = {"host": 0, "worker": 0}
        self.started = False
        self.cancelled = False
        self.terminal = False
        self.pending = {}
        self.seen = set()
        self.start = None
        self.version = None

    def accept(self, value, *, direction=None):
        frame = validate_frame(value)
        _require(self.version is None or frame["version"] == self.version, "PROTOCOL_VERSION_CHANGED")
        _require(not self.terminal, "PROTOCOL_AFTER_TERMINAL")
        _require(frame["run_id"] == self.run_id and canonical_json(frame["scope"]) == canonical_json(self.scope),
                 "PROTOCOL_IDENTITY_MISMATCH")
        kind, payload = frame["kind"], frame["payload"]
        actual_direction = "host" if kind in HOST_KINDS else "worker"
        _require(direction is None or direction == actual_direction, "PROTOCOL_DIRECTION_INVALID")
        _require(frame["seq"] == self.sequences[actual_direction] + 1, "PROTOCOL_SEQUENCE_INVALID")
        _require(self.started or kind == "start", "PROTOCOL_START_REQUIRED")
        _require(not self.cancelled or kind in {"event", "finished", "error"}, "PROTOCOL_AFTER_CANCEL")
        if kind == "start":
            _require(not self.started, "PROTOCOL_DUPLICATE_START")
        elif kind.endswith("_request"):
            rid = payload["request_id"]
            _require(rid not in self.seen and not self.pending, "PROTOCOL_REQUEST_DUPLICATE_OR_OVERLAP")
            if kind == "model_request":
                _require(payload["request"]["model"] == self.start["model"], "PROTOCOL_MODEL_IDENTITY_MISMATCH")
                names = {v["name"] for v in payload["request"]["tools"]}
                _require(names <= set(self.start["tools"]), "PROTOCOL_TOOL_SCOPE_INVALID")
                _require(payload["request"]["max_output_tokens"] <= self.start["limits"]["max_output_tokens"],
                         "PROTOCOL_OUTPUT_LIMIT_EXCEEDED")
            elif kind == "tool_request":
                _require(payload["tool"] in self.start["tools"], "PROTOCOL_TOOL_SCOPE_INVALID")
            elif kind == "jev_request":
                _require(self.start["purpose"] == "operation" or (
                    frame["version"] >= 2 and self.start["purpose"] == "protocol_probe"), "PROTOCOL_JEV_SCOPE_INVALID")
                if frame["version"] == 3:
                    _require(self.start["decision_mode"] == "pi_jev", "PROTOCOL_JEV_DISABLED")
                if frame["version"] >= 2:
                    _require(self.start.get("jev") is not None
                             and payload["model"] == self.start["jev"]["model"], "PROTOCOL_JEV_MODEL_MISMATCH")
        elif kind.endswith("_result"):
            rid = payload["request_id"]
            prior = self.pending.get(rid)
            _require(prior is not None and prior["kind"] == kind.replace("_result", "_request"),
                     "PROTOCOL_RESPONSE_UNCORRELATED")
            original = prior["payload"]
            if kind == "model_result":
                _require(payload["model"] == original["request"]["model"], "PROTOCOL_MODEL_IDENTITY_MISMATCH")
            elif kind == "tool_result":
                _require(all(payload[k] == original[k] for k in ("tool", "tool_call_id")),
                         "PROTOCOL_TOOL_RESULT_MISMATCH")
            else:
                _require(all(payload[k] == original[k] for k in (
                    "question_version", "candidate_sha256", "observation_sha256", "model")),
                    "PROTOCOL_JEV_BINDING_MISMATCH")
        elif kind == "finished":
            _require(not self.pending or payload["status"] in {"failed", "limit_reached"}, "PROTOCOL_PENDING_AT_FINISH")
            _require(not self.cancelled or payload["status"] == "cancelled", "PROTOCOL_CANCEL_STATUS_INVALID")
        # Mutate only after all assertions succeed.
        self.sequences[actual_direction] = frame["seq"]
        if kind == "start":
            self.started, self.start = True, deepcopy(payload)
            self.version = frame["version"]
        elif kind.endswith("_request"):
            self.pending[payload["request_id"]] = deepcopy(frame)
            self.seen.add(payload["request_id"])
        elif kind.endswith("_result"):
            del self.pending[payload["request_id"]]
        elif kind == "cancel":
            self.cancelled = True
            self.pending.clear()
        elif kind in {"finished", "error"}:
            self.terminal = True
        return frame


def fixture_start(purpose="operation"):
    """Explicit synthetic input only; not a frozen business plan or approval."""
    scope = {"profile": "workflow_operation", "project_id": 1, "workflow_id": "fixture-workflow",
             "stage_id": "fixture-stage", "attempt": 1, "owner": "fixture-owner",
             "contract_sha256": "1" * 64, "runtime_sha256": "2" * 64}
    if purpose == "analysis":
        scope = {"profile": "fault_analysis", "project_id": 1, "result_id": 1, "version": 2,
                 "expected_revision": 0, "request_id": "fixture-analysis", "evidence_sha256": "1" * 64,
                 "runtime_sha256": "2" * 64}
    tools = list(OPERATION_TOOLS) if purpose == "operation" else ["probe.read"] if purpose == "protocol_probe" else []
    return validate_frame({"version": 1, "run_id": "fixture-run", "seq": 1, "scope": scope,
        "kind": "start", "payload": {"purpose": purpose,
            "model": {"provider": "fixture", "model": "scripted-v1", "api": "openai-completions",
                      "configuration_sha256": "3" * 64},
            "prompt": "Synthetic protocol task; no business authorization.", "tools": tools,
            "limits": {"max_calls": 10, "max_tokens": 16000, "max_steps": 30, "max_iterations": 30,
                       "max_output_tokens": 500, "max_jev_calls": 2, "deadline_ms": 4102444800000},
            "counters": {key: 0 for key in Counters.model_fields},
            "approved_action_ids": ["fixture-action"] if purpose == "operation" else [],
            "observation_sha256": "4" * 64, "previous_candidate_sha256": None}})


def fixture_start_v3(purpose="operation", *, decision_mode):
    """Explicit v3 synthetic mode; the original fixture remains byte-compatible v1."""
    value = fixture_start(purpose)
    value["version"] = 3
    value["payload"].update(decision_mode=decision_mode, jev=None)
    if decision_mode == "pi_jev":
        value["payload"]["jev"] = {
            "model": {"provider": "typesafe", "model": "synthetic-jev", "api": "typesafe-systemone-v1",
                      "configuration_sha256": "b" * 64},
            "policy_version": "tool_task_fit_v1", "confidence_milli": 800,
            "probability_milli": 800, "max_output_tokens": 256,
        }
    return validate_frame(value)


def json_schema():
    frame, checkpoint = FRAME_ADAPTER.json_schema(), Checkpoint.model_json_schema()
    definitions = {**frame.pop("$defs"), **checkpoint.pop("$defs")}
    definitions.update(Frame=frame, Checkpoint=checkpoint)
    return {"$schema": "https://json-schema.org/draft/2020-12/schema", "$id": SCHEMA_ID,
            "$defs": definitions, "$ref": "#/$defs/Frame"}


def evaluate_vectors(document):
    results = []
    for key in ("vectors", "sequences", "checkpoints"):
        for item in document[key]:
            code = None
            try:
                if key == "vectors":
                    validate_frame(item["frame"])
                elif key == "checkpoints":
                    validate_checkpoint(item["checkpoint"], require_resumable=item["require_resumable"])
                else:
                    first = item["frames"][0]
                    state = ProtocolState(first["scope"], first["run_id"])
                    for frame in item["frames"]:
                        state.accept(frame)
            except ProtocolError as error:
                code = str(error)
            results.append({"id": item["id"], "group": key, "accepted": code is None,
                            "expected": item["valid"], "error": code})
    return {"results": results, "hashes": [{"id": item["id"], "sha256": digest(item["value"])}
                                           for item in document["hashes"]]}


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Export Pi IPC JSON Schema; no runtime calls.")
    commands = parser.add_mutually_exclusive_group(required=True)
    commands.add_argument("--schema", type=Path)
    commands.add_argument("--vectors", type=Path)
    args = parser.parse_args()
    if args.schema:
        args.schema.parent.mkdir(parents=True, exist_ok=True)
        args.schema.write_text(json.dumps(json_schema(), ensure_ascii=False, indent=2) + "\n")
    else:
        print(json.dumps(evaluate_vectors(json.loads(args.vectors.read_text())), ensure_ascii=False))
