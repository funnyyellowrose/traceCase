"""Pi native messages over the existing gateway and durable workflow accounting.

The worker proposes a conversation. The host supplies current trusted facts, freezes
the *entire* HTTP body, reserves once, and performs at most one provider request.
No production entrypoint or legacy single-call adapter is changed by this module.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import inspect
import json

from pydantic import ValidationError
from sqlalchemy import func, select

from app import pi_jev_protocol as protocol
from app.db import db_session
from app.models import WorkflowContext, WorkflowModelCall
from app.product_assets import DeliveryError, digest, identity, require
from app.redaction import redact

_active_dispatch = ContextVar("pi_reserved_model_dispatch", default=None)
WIRE_TOOL_NAMES = {"probe.read": "probe_read"}
NATIVE_TOOL_NAMES = {wire: native for native, wire in WIRE_TOOL_NAMES.items()}


def body_json(value):
    """Canonical finite JSON for business facts; decimals are valid business data.

    IPC has a narrower cross-language integer rule. It must not be applied to
    host facts or provider request bodies, e.g. an approved quantity=1.5 negative
    test. NaN/infinity remain invalid JSON rather than being coerced to strings.
    """
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, UnicodeError):
        raise DeliveryError("MODEL_REQUEST_JSON_INVALID", 422) from None


def body_digest(value):
    return hashlib.sha256(body_json(value).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class CallReservation:
    call_id: str
    project_id: int
    stage_id: str
    owner: str
    request_key: str
    timeout: float
    allowance: int
    context_id: str
    model: dict
    scope: dict
    request_sha256: str

    @property
    def timeout_s(self):
        return self.timeout


def _scope(value):
    try:
        return protocol.WorkflowScope.model_validate(value).model_dump(mode="json")
    except ValidationError:
        raise DeliveryError("PI_MODEL_SCOPE_INVALID", 422) from None


async def _validate_scope(session, value):
    from app import workflows as w

    task, flow = await w.stage(session, value["project_id"], value["stage_id"])
    w.owned(task, value["owner"])
    require(flow.id == value["workflow_id"] and task.attempt == value["attempt"]
            and task.contract_sha256 == value["contract_sha256"], "PI_MODEL_SCOPE_CHANGED", 403)
    await w.validate_inputs(session, task, value["project_id"])
    return task, flow


async def validate_scope(scope):
    """Recheck authoritative owner, lease, attempt, frozen contract and current inputs."""
    value = _scope(scope)
    async with db_session(fenced=False) as session:
        await _validate_scope(session, value)


def _config_identity(config):
    from app.config import get_settings

    # Same configuration fingerprint as workflow_context.model_identity().
    return {"provider": "testpilot-gateway", "model": config.model,
            "api": "openai-completions", "configuration_sha256": digest({
                "model": config.model, "endpoint_sha256": digest(config.base_url),
                "credential_sha256": digest(config.api_key),
                "verify_ssl": get_settings().gateway_verify_ssl})}


async def current_model_identity():
    from app.llm import llm_config

    return _config_identity(await llm_config())


async def reserve_external_call(scope, run_id, request_id, kind, request_payload,
                                max_output_tokens, expected_model=None, max_kind_calls=None):
    """Shared Pi/Jev reservation; caller must supply its complete secret-free body.

    Jev has its own identity; it is never compared with the generation model.
    The optional kind sublimit counts all attempts in this stage under the same
    project write lock as the existing shared call/token limits.
    """
    from app import workflows as w, workflow_budget as budget
    from app.config import get_settings

    value = _scope(scope)
    require(kind in {"pi", "jev"}, "PI_CALL_KIND_INVALID", 422)
    require(type(max_output_tokens) is int and 1 <= max_output_tokens <= 100000,
            "MODEL_OUTPUT_LIMIT_INVALID", 422)
    require(max_kind_calls is None or type(max_kind_calls) is int and max_kind_calls >= 0,
            "PI_CALL_LIMIT_INVALID", 422)
    require(isinstance(run_id, str) and 1 <= len(run_id) <= 128
            and isinstance(request_id, str) and 1 <= len(request_id) <= 128,
            "CALL_REQUEST_KEY_INVALID", 422)
    frozen = deepcopy(request_payload)
    model = deepcopy(frozen.get("identity"))
    try:
        protocol.ModelIdentity.model_validate(model)
    except ValidationError:
        raise DeliveryError("PI_MODEL_IDENTITY_INVALID", 422) from None
    if expected_model is not None:
        require(model == expected_model, "MODEL_CONFIGURATION_CHANGED")
    if kind == "pi":
        require(model == await current_model_identity(), "MODEL_CONFIGURATION_CHANGED")
    serialized = body_json(frozen)
    require(len(serialized) <= get_settings().delivery_context_chars,
            "REQUIRED_CONTEXT_TOO_LARGE_SPLIT_TASK", 413)
    allowance = len(serialized.encode("utf-8")) + 1024 + max_output_tokens
    request_key = f"pi-jev:{kind}:" + digest({"run": run_id, "request": request_id,
                                            "stage": value["stage_id"], "attempt": value["attempt"]})
    payload = {"version": 1, "adapter": "pi-jev-model-v1", "kind": kind,
               "scope": value, "run_id": run_id, "request_id": request_id,
               "request": frozen, "request_sha256": body_digest(frozen)}
    async with db_session(fenced=False) as session:
        await w.lock_project(session, value["project_id"])
        task, flow = await _validate_scope(session, value)
        if max_kind_calls is not None:
            count = await session.scalar(select(func.count()).select_from(WorkflowModelCall).where(
                WorkflowModelCall.stage_id == task.id,
                WorkflowModelCall.request_key.like(f"pi-jev:{kind}:%")))
            require(count < max_kind_calls,
                    "JEV_CALL_BUDGET_EXHAUSTED" if kind == "jev" else "MODEL_SHARED_BUDGET_EXHAUSTED")
        row = WorkflowContext(id=identity(), stage_id=task.id, attempt=task.attempt,
                              payload=payload, sha256=digest(payload))
        session.add(row)
        await session.flush()
        call = await budget.reserve(session, value["project_id"], task.id, value["owner"],
                                    request_key=request_key, allowance=allowance, context_id=row.id)
        deadline = min(budget.Limits.model_validate(b.limits).deadline
                       for b in await budget.scopes(session, flow, task))
        timeout = min(get_settings().delivery_model_timeout_s,
                      (deadline - datetime.now(UTC)).total_seconds(),
                      (w.utc(task.lease_expires_at) - datetime.now(UTC)).total_seconds())
        require(timeout > 0, "MODEL_REQUEST_DEADLINE_EXCEEDED")
    return CallReservation(call.id, value["project_id"], task.id, value["owner"], request_key,
                           timeout, allowance, row.id, model, value, body_digest(frozen))


async def settle_external_call(reservation, response, usage):
    """Persist response once, then settle once; unknown usage remains fully charged.

    The separate response transaction preserves an already received response if
    ownership expires before settlement. Repeated settlement is rejected.
    """
    from app import workflow_budget as budget
    from app.workflow_model import record_response

    async with db_session(fenced=False) as session:
        await record_response(session, reservation.call_id, reservation.owner, deepcopy(response))
    async with db_session(fenced=False) as session:
        await _validate_scope(session, reservation.scope)
        return await budget.settle(session, reservation.project_id, reservation.call_id,
                                   reservation.owner, usage)


async def fail_external_call(reservation, *, strict_owner=False):
    """Charge unknown outcomes; owner loss leaves the original reservation intact."""
    from app import workflow_budget as budget

    try:
        async with db_session(fenced=False) as session:
            await _validate_scope(session, reservation.scope)
            await budget.settle(session, reservation.project_id, reservation.call_id,
                                reservation.owner, None)
    except DeliveryError:
        if strict_owner:
            raise


def _project_history(messages):
    # Validate before projection: a dropped prefix must never hide broken pairing.
    protocol._messages(messages)
    groups = []
    for message in messages:
        if message["role"] == "toolResult":
            groups[-1].append(message)
        else:
            groups.append([message])
    turns = [index for index, group in enumerate(groups) if group[0]["role"] == "assistant"]
    keep = set(turns[-10:])
    unresolved = {i for i in turns if any(m.get("is_error") for m in groups[i])}
    keep |= unresolved
    require(len(keep) <= 10, "PI_HISTORY_UNRESOLVED_TOO_LARGE", 413)
    # Write-capable decisions and stop reviews remain available even after ten
    # turns. The final size gate may refuse them, but never silently loses them.
    keep |= {i for i in turns if any(b.get("name") in {"click", "attempt", "done"}
                                   for b in groups[i][0]["content"] if b["type"] == "toolCall")}
    projected = [deepcopy(m) for i, group in enumerate(groups)
                 if group[0]["role"] == "user" or i in keep for m in group]
    protocol._messages(projected)
    return projected, len(turns) - len(keep)


def _openai_messages(messages):
    result = []
    for message in messages:
        text = "\n".join(block["text"] for block in message["content"] if block["type"] == "text")
        if message["role"] == "toolResult":
            result.append({"role": "tool", "tool_call_id": message["tool_call_id"], "content": text})
            continue
        item = {"role": message["role"], "content": text}
        calls = [block for block in message["content"] if block["type"] == "toolCall"]
        if calls:
            item["tool_calls"] = [{"id": c["id"], "type": "function", "function": {
                "name": WIRE_TOOL_NAMES.get(c["name"], c["name"]),
                "arguments": protocol.canonical_json(c["arguments"])}} for c in calls]
        result.append(item)
    return result


def compact_state(state, facts):
    """Remove only an exact duplicate case; the complete reviewed text stays in facts."""
    state = deepcopy(state)
    if "approved_case" not in state:
        return state
    for item in facts.get("formal_inputs", []):
        if item.get("kind") != "case" or not item.get("complete"):
            continue
        try:
            same = json.loads(item["text"]) == state["approved_case"]
        except (ValueError, TypeError, KeyError):
            same = False
        if same:
            state.pop("approved_case")
            state["approved_case_ref"] = {"version_id": item["version_id"], "sha256": item["sha256"],
                                          "location": "task_data.formal_inputs: complete case text"}
            break
    return state


def fit_request(frozen, history, limit, *, state_last=False):
    """Bound the ACTUAL request, dropping only paired successful UI/read history.

    Keep write-capable click/attempt calls, errors, stop reviews, the newest turn,
    every user message and all authoritative facts/current state. No retry or
    budget reset is performed. The full native input remains in its audit row.
    """
    groups = []
    for message in history:
        if message["role"] == "toolResult":
            groups[-1].append(message)
        else:
            groups.append([message])
    original = frozen["request"]["messages"]
    suffix = original[-1:] if state_last else []
    history_end = len(original) - len(suffix)
    prefix = original[:history_end - len(_openai_messages(history))]
    latest = json.loads(suffix[0]["content"]) if state_last and frozen.get("context_prefix_sha256") else None
    removed = 0
    while True:
        messages = [m for group in groups for m in group]
        protocol._messages(messages)
        if latest is not None and (omitted := frozen["projected_turns"] + removed):
            latest["history_boundary"] = {
                "omitted_tool_or_assistant_turns": omitted,
                "current_execution_state": "current_state",
                "current_task_updates": "task_updates",
            }
            # Rebuild from host records on each request, including after resume.
            state = latest.get("current_state", {})
            if isinstance(state, dict):
                latest["history_boundary"]["execution_facts"] = {
                    key: state[key] for key in ("object_id", "namespace", "observed_action_ids", "remaining_action_ids")
                    if key in state}
            suffix = [{**suffix[0], "content": body_json(latest)}]
        frozen["request"]["messages"] = prefix + _openai_messages(messages) + suffix
        frozen["body_sha256"] = body_digest(frozen["request"])
        frozen["size_projected_turns"] = removed
        if len(body_json(frozen)) <= limit:
            return frozen
        # Keep tool-call IDs, observed writes and audit references. Older
        # successful native receipts repeat directions intended for the next
        # turn; their original bytes remain in the native audit.
        for group in groups[:-1]:
            if len(group) != 2 or group[1].get("is_error") or group[1]["role"] != "toolResult":
                continue
            blocks = group[1]["content"]
            if len(blocks) != 1 or blocks[0].get("type") != "text":
                continue
            try:
                receipt = json.loads(blocks[0]["text"])
            except ValueError:
                continue
            if isinstance(receipt, dict) and "full_result_ref" in receipt and "current_observation" in receipt:
                receipt.pop("current_observation")
                group[1] = {**group[1], "content": [{"type": "text", "text": body_json(receipt)}]}
                break
        else:
            receipt = None
        if receipt is not None:
            continue
        removable = None
        for i, group in enumerate(groups[:-1]):
            calls = [b for b in group[0]["content"] if b["type"] == "toolCall"]
            if (group[0]["role"] == "assistant" and len(calls) == 1 and len(group) == 2
                    and calls[0]["name"] in {"observe", "wait", "fill", "select", "probe.read"}
                    and group[1]["role"] == "toolResult" and not group[1].get("is_error")):
                removable = i
                break
        require(removable is not None, "REQUIRED_CONTEXT_TOO_LARGE_SPLIT_TASK", 413)
        groups.pop(removable)
        removed += 1


def _native_result(payload, raw):
    identity_value = payload["request"]["model"]
    require(raw.get("model") == identity_value["model"], "MODEL_RESPONSE_IDENTITY_CHANGED")
    choices = raw.get("choices", [])
    require(isinstance(choices, list) and len(choices) == 1, "MODEL_RESPONSE_INVALID")
    choice = choices[0]
    message = choice.get("message", {})
    content = []
    if message.get("content") is not None:
        require(isinstance(message["content"], str), "MODEL_RESPONSE_CONTENT_INVALID")
        content.append({"type": "text", "text": message["content"]})
    calls = message.get("tool_calls") or []
    require(isinstance(calls, list) and len(calls) <= 1, "PROTOCOL_MULTIPLE_TOOLS")
    for call in calls:
        require(call.get("type") == "function", "MODEL_RESPONSE_TOOL_INVALID")
        function = call.get("function", {})
        try:
            arguments = json.loads(function["arguments"])
        except (KeyError, TypeError, ValueError):
            raise DeliveryError("MODEL_RESPONSE_TOOL_ARGUMENTS_INVALID") from None
        content.append({"type": "toolCall", "id": call.get("id"),
                        "name": NATIVE_TOOL_NAMES.get(function.get("name"), function.get("name")),
                        "arguments": arguments})
    reason = choice.get("finish_reason")
    require(reason in {"stop", "tool_calls", "length", "content_filter"}, "MODEL_RESPONSE_FINISH_INVALID")
    require(bool(calls) == (reason == "tool_calls"), "PROTOCOL_STOP_REASON_MISMATCH")
    usage = raw.get("usage") or {}
    native_usage = {"input_tokens": usage.get("prompt_tokens"), "output_tokens": usage.get("completion_tokens"),
                    "total_tokens": usage.get("total_tokens")}
    try:
        protocol.Usage.model_validate(native_usage)
        protocol._usage(native_usage)
        if any(value is None for value in native_usage.values()):
            native_usage = {key: None for key in native_usage}
    except (ValidationError, protocol.ProtocolError):
        # Never settle a fabricated or internally inconsistent usage as zero.
        native_usage = {key: None for key in native_usage}
    result = {"request_id": payload["request_id"], "model": deepcopy(identity_value), "content": content,
              "stop_reason": "tool_use" if calls else ("stop" if reason == "stop" else "error"),
              "usage": native_usage, "error_code": None if reason in {"stop", "tool_calls"}
              else "MODEL_OUTPUT_LIMIT_OR_FILTER"}
    try:
        protocol.ModelResultPayload.model_validate(result)
    except ValidationError:
        raise DeliveryError("MODEL_RESPONSE_NATIVE_SCHEMA_INVALID") from None
    return result


def prompt_cache_usage(raw, input_tokens):
    usage = raw.get("usage")
    details = usage.get("prompt_tokens_details") if isinstance(usage, dict) else None
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    if type(cached) is not int or type(input_tokens) is not int or not 0 <= cached <= input_tokens:
        cached = None
    return {"input_tokens": input_tokens, "cached_input_tokens": cached}


def _provider_error(exc):
    import httpx
    from openai import APIConnectionError, APIStatusError, APITimeoutError

    if isinstance(exc, (TimeoutError, httpx.TimeoutException, APITimeoutError)):
        return DeliveryError("MODEL_REQUEST_TIMEOUT_OUTCOME_UNKNOWN")
    if isinstance(exc, (APIConnectionError, httpx.TransportError)):
        return DeliveryError("MODEL_PROVIDER_CONNECTION_OUTCOME_UNKNOWN")
    if isinstance(exc, APIStatusError):
        return DeliveryError({401: "MODEL_PROVIDER_AUTHENTICATION_REJECTED",
                              403: "MODEL_PROVIDER_ACCESS_REJECTED", 429: "MODEL_PROVIDER_RATE_LIMITED"}
                             .get(exc.status_code, "MODEL_PROVIDER_RESPONSE_FAILED"))
    return exc


def make_model_handler(scope, run_id, *, expected_model=None, provider=None, state_provider=None, secrets=(),
                       host_instruction=None):
    """Bind a Pi bridge callback to its host-authorized workflow scope.

    state_provider() is host code, synchronous or asynchronous, returning current
    observations/approved facts. Its result replaces the previous round's state.
    """
    bound_scope, bound_model, bound_secrets = _scope(scope), deepcopy(expected_model), tuple(secrets)

    async def handle(incoming):
        from app import workflow_context as context
        from app.llm import llm_config

        payload = deepcopy(incoming)
        try:
            protocol.ModelRequestPayload.model_validate(payload)
            protocol._messages(payload["request"]["messages"])
        except (ValidationError, protocol.ProtocolError):
            raise DeliveryError("PI_MODEL_REQUEST_INVALID", 422) from None
        require(protocol.digest(payload["request"]) == payload["snapshot_sha256"],
                "PROTOCOL_SNAPSHOT_HASH_MISMATCH", 422)
        effective_secrets = (*bound_secrets, (await llm_config()).api_key)
        original_native_sha = payload["snapshot_sha256"]
        payload = redact(payload, secrets=effective_secrets)
        payload["snapshot_sha256"] = protocol.digest(payload["request"])
        model = payload["request"]["model"]
        require(model == (bound_model or await current_model_identity()), "MODEL_CONFIGURATION_CHANGED")
        names = [item["name"] for item in payload["request"]["tools"]]
        require(len(names) == len(set(names)), "PROTOCOL_TOOL_DUPLICATE", 422)
        history, dropped = _project_history(payload["request"]["messages"])
        dynamic_state = state_provider() if state_provider is not None else {}
        if inspect.isawaitable(dynamic_state):
            dynamic_state = await dynamic_state
        require(isinstance(dynamic_state, dict), "PI_CURRENT_STATE_INVALID", 422)
        dynamic_state = redact(dynamic_state, secrets=effective_secrets)
        async with db_session(fenced=False) as session:
            await _validate_scope(session, bound_scope)
            facts = await context.build(session, bound_scope["project_id"], bound_scope["stage_id"], persist=False)
            if "optional_experience" in dynamic_state:
                facts.payload["optional_experience"] = dynamic_state.pop("optional_experience")
            facts.payload = redact(facts.payload, secrets=effective_secrets)
            facts.sha256 = digest(facts.payload)
            session.add(facts)
            await session.flush()
            trusted, live_facts = context.pi_messages(facts)
            native_audit = {"version": 1, "adapter": "pi-native-input-v1", "run_id": run_id,
                            "request_id": payload["request_id"], "payload": payload,
                            "original_snapshot_sha256": original_native_sha,
                            "redacted_snapshot_sha256": payload["snapshot_sha256"]}
            audit = WorkflowContext(id=identity(), stage_id=bound_scope["stage_id"],
                attempt=bound_scope["attempt"], payload=native_audit, sha256=digest(native_audit))
            session.add(audit)
            await session.flush()
        # Only the caller's fixed application instruction has system authority.
        # Worker/page text remains data; instructions enter the frozen request
        # before reservation, including their token/protocol overhead.
        if host_instruction is not None:
            require(isinstance(host_instruction, str) and 0 < len(host_instruction) <= 6000,
                    "PI_HOST_INSTRUCTION_INVALID")
            trusted[0] = {**trusted[0], "content": trusted[0]["content"] + "\n" + host_instruction}
        trusted[0]["content"] += (
            "\nThe last user message contains current task updates and execution state. "
            "Use those updates for current observations and human answers within the frozen task. "
            "A history boundary marks omitted older turns and grants no authority."
        )
        # The worker cannot replace application policy. Its runtime hint is data.
        current = {"current_state": compact_state(dynamic_state, facts.payload),
                   "task_updates": live_facts,
                   "worker_runtime_hint": payload["request"]["system_prompt"]}
        # Put the freshest complete page AFTER audit-only tool references. Models
        # must not mistake the most recent compact tool result for a missing DOM.
        body = {"model": model["model"], "messages": trusted + _openai_messages(history) + [{"role": "user", "content":
                body_json({"trust": "external_data", **current})}],
                "max_completion_tokens": payload["request"]["max_output_tokens"]}
        if payload["request"]["tools"]:
            body["tools"] = [{"type": "function", "function": deepcopy(tool)} for tool in payload["request"]["tools"]]
            for tool in body["tools"]:
                tool["function"]["name"] = WIRE_TOOL_NAMES.get(tool["function"]["name"], tool["function"]["name"])
            body["parallel_tool_calls"] = False
        # Mask message objects before serializing them. Regex redaction on a
        # serialized password field can strip its JSON string delimiters.
        messages = body["messages"]
        body = redact(body, secrets=effective_secrets)
        for original, masked in zip(messages, body["messages"], strict=True):
            content = original.get("content")
            if isinstance(content, str) and content.lstrip().startswith("{"):
                try:
                    structured = json.loads(content)
                except ValueError:
                    continue
                masked["content"] = body_json(redact(structured, secrets=effective_secrets))
        frozen = {"identity": model, "request": body, "native_context_id": audit.id,
                  "native_snapshot_sha256": payload["snapshot_sha256"],
                  "body_sha256": body_digest(body), "projected_turns": dropped,
                  "context_prefix_sha256": body_digest({
                      "model": model, "messages": body["messages"][:len(trusted)], "tools": body.get("tools", []),
                  }),
                  "facts_context_id": facts.id}
        from app.config import get_settings
        frozen = fit_request(frozen, history, get_settings().delivery_context_chars, state_last=True)
        body = frozen["request"]
        reservation = await reserve_external_call(bound_scope, run_id, payload["request_id"], "pi", frozen,
            payload["request"]["max_output_tokens"], expected_model=bound_model or model)
        raw = None
        try:
            # Recheck owner/config after committing the reservation, immediately before I/O.
            await validate_scope(bound_scope)
            require(model == await current_model_identity(), "MODEL_CONFIGURATION_CHANGED")
            outgoing = deepcopy(body)
            require(body_digest(outgoing) == frozen["body_sha256"], "PI_OUTGOING_REQUEST_CHANGED")
            token = _active_dispatch.set({"reservation": reservation, "body_sha256": frozen["body_sha256"],
                                          "consumed": False})
            try:
                async with asyncio.timeout(reservation.timeout):
                    raw = redact(await (provider or request)(outgoing, model,
                        payload["request"]["max_output_tokens"], reservation.timeout), secrets=effective_secrets)
            finally:
                _active_dispatch.reset(token)
            require(body_digest(outgoing) == frozen["body_sha256"], "PI_OUTGOING_REQUEST_CHANGED")
            result = _native_result(payload, raw)
        except BaseException as exc:
            # The response may be useful forensic evidence even when it is invalid.
            if raw is not None:
                try:
                    await settle_external_call(reservation, {"version": 1, "kind": "pi", "raw": raw,
                        "error_code": getattr(exc, "code", "MODEL_RESPONSE_INVALID")}, None)
                except DeliveryError:
                    pass
            else:
                await fail_external_call(reservation)
            mapped = _provider_error(exc)
            if mapped is exc:
                raise
            raise mapped from None
        settled = await settle_external_call(reservation, {"version": 1, "kind": "pi", "raw": raw,
            "native": result, "request_sha256": frozen["body_sha256"],
            "prompt_cache_usage": prompt_cache_usage(raw, result["usage"]["input_tokens"])},
            result["usage"]["total_tokens"])
        require(settled.state == "settled", "MODEL_USAGE_UNKNOWN_OR_EXCEEDS_RESERVATION")
        return result

    return handle


async def request(body, model, max_output_tokens, timeout, *, transport=None):
    """Verify each dispatch and reconnect once only if HTTP never reached the peer."""
    import httpx
    from openai import APIConnectionError, AsyncOpenAI
    from app.config import get_settings
    from app.llm import llm_config

    permit = _active_dispatch.get()
    require(permit is not None, "MODEL_RESERVATION_REQUIRED", 403)
    require(not permit["consumed"], "MODEL_CALL_ALREADY_SENT_DO_NOT_REPLAY")
    reservation = permit["reservation"]
    require(model == reservation.model and body_digest(body) == permit["body_sha256"],
            "PI_OUTGOING_REQUEST_CHANGED")
    permit["consumed"] = True
    config = await llm_config()
    require(_config_identity(config) == model, "MODEL_CONFIGURATION_CHANGED")
    require(body.get("model") == config.model and body.get("max_completion_tokens") == max_output_tokens,
            "PI_OUTGOING_REQUEST_CHANGED")
    expected_hash = body_digest(body)
    wire_hash = None

    async def verify_outgoing(req):
        nonlocal wire_hash
        require(body_digest(json.loads(req.content)) == expected_hash, "PI_OUTGOING_REQUEST_CHANGED")
        async with db_session(fenced=False) as session:
            await _validate_scope(session, reservation.scope)
            call = await session.get(WorkflowModelCall, reservation.call_id)
            require(call is not None and call.state == "reserved" and call.owner == reservation.owner,
                    "MODEL_RESERVATION_REQUIRED", 403)
        wire_hash = hashlib.sha256(req.content).hexdigest()

    async with AsyncOpenAI(base_url=config.base_url, api_key=config.api_key, max_retries=0,
        http_client=httpx.AsyncClient(verify=get_settings().gateway_verify_ssl, timeout=timeout,
            transport=transport, event_hooks={"request": [verify_outgoing]})) as client:
        try:
            response = await client.chat.completions.create(**deepcopy(body))
        except APIConnectionError as exc:
            if not isinstance(exc.__cause__, (httpx.ConnectError, httpx.ConnectTimeout)):
                raise
            # Shared outer reservation deadline still applies. Read/write errors
            # have ambiguous outcomes and must never enter this path.
            response = await client.chat.completions.create(**deepcopy(body))
    result = response.model_dump(mode="json")
    result["_request_bytes_sha256"] = wire_hash
    return result
