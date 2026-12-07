"""PM06: bounded Pi tools reuse the supervised browser and original admission.

This module never creates a browser or approves a business request. The existing
``on_event`` callback still matches the actual HTTP request and persists intent.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import json

from pydantic import ValidationError
from sqlalchemy import select

from app import agent_contracts as contracts, execution_admission as admission
from app import execution_operation as operation, execution_runtime as runtime
from app import product_assets as a, workflow_queue as q, workflows as w
from app.db import db_session
from app.models import ExecutionBinding, WorkflowAction, WorkflowEvent
from app.pi_jev_protocol import (
    OPERATION_TOOLS, ToolArguments, ToolRequestPayload, ToolResultPayload, WorkflowScope, digest,
)
from app.redaction import redact

CAPABILITY_KINDS = {"execution", "verification", "assertion", "evidence", "build"}
ARGUMENTS = {
    "observe": set(), "done": set(), "attempt": {"action_id"},
    "click": {"selector", "timeout_ms"}, "wait": {"selector", "timeout_ms"},
    "fill": {"selector", "value", "timeout_ms"}, "select": {"selector", "value", "timeout_ms"},
}


def choice_from_request(tool, arguments):
    """Exact Pi schema -> existing Choice, including its existing 5000ms default."""
    a.require(tool in OPERATION_TOOLS, "PI_TOOL_NOT_ALLOWED")
    a.require(type(arguments) is dict and set(arguments) <= ARGUMENTS[tool], "PI_TOOL_ARGUMENTS_INVALID")
    try:
        ToolArguments.model_validate(arguments)
        return operation.Choice.model_validate({"tool": tool, **arguments}, strict=True)
    except ValidationError:
        raise a.DeliveryError("PI_TOOL_ARGUMENTS_INVALID") from None


def _values(value):
    """UI values come from frozen/resolved data, never from page instructions."""
    if isinstance(value, dict):
        # Unresolved typed bindings cannot become literal input values.
        if "$binding" in value or "$route" in value:
            return set()
        return set().union(*(_values(v) for v in value.values())) if value else set()
    if isinstance(value, list):
        return set().union(*(_values(v) for v in value)) if value else set()
    if type(value) is bool:
        return {"true" if value else "false"}
    if type(value) in {str, int, float}:
        return {str(value)}
    return set()


def known_binding_values(bound_actions):
    """Read available declared bindings without generating a new request key.

    A UI action can await its ui_request_key while its other input bindings are
    already available. BoundActions.ready() correctly omits that whole action;
    these individually verified values can still be used to fill its form.
    """
    from app.case_semantics import resolve

    result = []
    for name, spec in bound_actions.specs.items():
        if spec.source in {"request_key", "ui_request_key"} and name not in bound_actions.generated:
            continue
        try:
            result.append(resolve({"$binding": name}, bound_actions.specs, bound_actions.initial,
                                  bound_actions.responses, bound_actions.inputs, dict(bound_actions.generated)))
        except a.DeliveryError as exc:
            if str(exc) != "BINDING_SOURCE_NOT_YET_OBSERVED":
                raise
    return result


def check_choice(choice, *, case, observation, attempts, resolved_actions, observed_actions, binding,
                 resolved_values=()):
    """Check candidate provenance; final request/role/object checks remain on_event.

    Approved invalid quantities/amounts/roles are valid *test inputs*. This check
    compares with frozen values and never applies the website's business rules.
    """
    declared = {action.id: action for action in case.actions}
    a.require(set(observed_actions) <= declared.keys(), "PI_OBSERVED_ACTIONS_OUTSIDE_CASE")
    if choice.tool == "attempt":
        a.require(choice.action_id in declared and choice.action_id in attempts
                  and choice.action_id not in observed_actions, "ATTEMPT_NOT_FROZEN")
        action = declared[choice.action_id]
        a.require(case.schema_version == "functional-case-v1" or action.channel == "api", "ATTEMPT_CHANNEL_NOT_APPROVED")
        a.require(not action.allowed_object_ids or any(operation.object_matches(case, value, binding["object_id"])
                  for value in action.allowed_object_ids), "ACTUAL_OBJECT_NOT_APPROVED")
    # Keep the original CSS capability: existing controls often have no DOM id
    # and use [data-action], [data-order], or scoped name/type selectors. Choice
    # still validates the selector field; the browser retains navigation/request
    # restrictions and actual-write admission. Page text never grants authority.
    if choice.tool in {"fill", "select"}:
        values = set().union(*(_values(data.value) for data in case.data.values())) if case.data else set()
        # The task's explicitly bound object and namespace are host facts. Do not
        # admit unrelated IDs simply because they appear in the DOM.
        values.update((binding["object_id"], binding["namespace"]))
        for action in [*case.actions, *resolved_actions]:
            if action.id not in observed_actions:
                values.update(_values(action.approved_input))
        for value in resolved_values:
            values.update(_values(value))
        a.require(choice.value in values, "PI_VALUE_NOT_FROZEN")
    return choice


class OperationTools:
    """Task-local callback for ``run_pi``; construction is not authorization.

    ``attempts`` and ``resolved_actions`` must be existing host resolver functions.
    The shared observed_actions set is written only by the trusted browser event
    handler after durable evidence. Worker claims cannot update it.
    """

    def __init__(self, scope, case, observation, *, binding, attempts, resolved_actions,
                 observed_actions, browser, on_event, secrets=(), resolved_values=None):
        self.scope = WorkflowScope.model_validate(scope).model_dump()
        self.case = case.model_copy(deep=True)
        self.case_sha256 = a.digest(self.case.model_dump(mode="json"))
        self.binding = {key: deepcopy(binding[key]) for key in ("id", "object_id", "namespace")}
        self.observation = deepcopy(observation)
        self.attempts, self.resolved_actions = attempts, resolved_actions
        self.resolved_values = resolved_values or (lambda: [])
        self.observed_actions, self.browser, self.on_event = observed_actions, browser, on_event
        self.secrets = tuple(secrets)
        self.history = []
        self.stop_feedback = None
        self._requests, self._calls = set(), set()
        self._lock = asyncio.Lock()

    @property
    def observation_sha256(self):
        # Opaque host evidence hash; business observations may contain finite
        # decimals. Protocol counters/candidates retain their stricter contract.
        return a.digest(self.observation)

    @property
    def all_actions_observed(self):
        declared = {action.id for action in self.case.actions}
        a.require(self.observed_actions <= declared, "PI_OBSERVED_ACTIONS_OUTSIDE_CASE")
        return self.observed_actions == declared

    async def authorize(self, scope):
        a.require(scope == self.scope, "PI_TOOL_SCOPE_CHANGED")
        pid, sid, owner = (self.scope[key] for key in ("project_id", "stage_id", "owner"))
        async with db_session(fenced=False) as session:
            await q.gate(session)
            work, task, flow, plan, case, _, target = await runtime.validate(
                session, pid, sid, capability_kinds=CAPABILITY_KINDS)
            w.owned(task, owner)
            a.require(task.role == "operation" and task.mode == "execute" and work.work_descriptor["mode"] == "execute",
                      "PI_OPERATION_MODE_REQUIRED")
            a.require(task.workflow_id == flow.id == self.scope["workflow_id"]
                      and task.attempt == self.scope["attempt"]
                      and task.contract_sha256 == self.scope["contract_sha256"], "PI_TOOL_SCOPE_CHANGED")
            contracts.verify_capabilities(w.envelope_for(task))
            a.require(a.digest(admission.runtime_identity()) == self.scope["runtime_sha256"], "EXECUTION_RUNTIME_CHANGED")
            a.require(a.digest(case.model_dump(mode="json")) == self.case_sha256
                      and a.digest(self.case.model_dump(mode="json")) == self.case_sha256, "PI_FROZEN_CASE_CHANGED")
            binding = await session.get(ExecutionBinding, self.binding["id"])
            a.require(binding is not None and binding.project_id == pid and binding.target_id == target["id"]
                      and binding.plan_id == plan.id and binding.state == "ready"
                      and binding.object_id == self.binding["object_id"] == work.work_descriptor["object_id"]
                      and binding.namespace == self.binding["namespace"] == work.work_descriptor["namespace"]
                      and work.work_descriptor.get("binding_id") == binding.id, "EXECUTION_BINDING_NOT_READY")
        return True

    async def __call__(self, payload):
        # A local lock also protects direct callback users, outside the serial Pi
        # transport. Never let two candidates consume one observation concurrently.
        async with self._lock:
            try:
                ToolRequestPayload.model_validate(payload)
            except ValidationError:
                raise a.DeliveryError("PI_TOOL_REQUEST_INVALID") from None
            payload = deepcopy(payload)
            choice = choice_from_request(payload["tool"], payload["arguments"])
            a.require(payload["candidate_sha256"] == digest({"tool": payload["tool"], "arguments": payload["arguments"]}),
                      "PROTOCOL_CANDIDATE_HASH_MISMATCH")
            a.require(payload["observation_sha256"] == self.observation_sha256, "PI_TOOL_OBSERVATION_CHANGED")
            a.require(payload["request_id"] not in self._requests and payload["tool_call_id"] not in self._calls,
                      "PI_TOOL_ALREADY_REQUESTED")
            await self.authorize(self.scope)
            templates = deepcopy(self.attempts())
            resolved = self.resolved_actions()
            check_choice(choice, case=self.case, observation=self.observation, attempts=templates,
                         resolved_actions=resolved, observed_actions=self.observed_actions, binding=self.binding,
                         resolved_values=self.resolved_values())
            self._requests.add(payload["request_id"])
            self._calls.add(payload["tool_call_id"])
            admitted = choice.tool != "done"
            if choice.tool == "done":
                # A durable stage-wide review survives new handlers and attempts.
                # A review can only read the page, never replay a business write.
                async with db_session(fenced=False) as session:
                    await w.lock_project(session, self.scope["project_id"])
                    task, flow = await w.stage(session, self.scope["project_id"], self.scope["stage_id"])
                    w.owned(task, self.scope["owner"])
                    reviewed = await session.scalar(select(WorkflowEvent.id).where(
                        WorkflowEvent.stage_id == task.id, WorkflowEvent.event == "pi_stop_review").limit(1))
                    written = await session.scalar(select(WorkflowAction.id).where(
                        WorkflowAction.stage_id == task.id).limit(1))
                    reason = ("APPROVED_ACTIONS_OBSERVED" if self.all_actions_observed else
                              "BUSINESS_WRITE_ALREADY_RECORDED" if written else
                              "STOP_REVIEW_ALREADY_USED" if reviewed else "UNFINISHED_ACTIONS_REFRESH_ONCE")
                    admitted = reason == "UNFINISHED_ACTIONS_REFRESH_ONCE"
                    self.stop_feedback = {"status": "continue" if admitted else "stop", "reason": reason,
                        "remaining_action_ids": sorted({x.id for x in self.case.actions} - self.observed_actions),
                        "instruction": "Check current controls and finish only pending approved actions; if blocked, explain the missing condition and use done. Never replay a submitted action."}
                    w.event(session, flow, "pi_stop_review", "system:operation", self.stop_feedback, task)
            if admitted:
                # This is the original shared workflow/stage counter and owner
                # gate, not a replacement in-memory browser-step budget.
                await operation.step(self.scope["project_id"], self.scope["stage_id"], self.scope["owner"],
                                     "observe" if choice.tool == "done" else choice.tool)
                await self.authorize(self.scope)
                command = {"tool": "observe"} if choice.tool == "done" else choice.model_dump(exclude_none=True)
                if choice.tool == "attempt":
                    command["trusted_template"] = templates[choice.action_id]
                self.observation = await self.browser.request(command, self.on_event)
                await self.authorize(self.scope)
                self.history.append(redact({"tool": choice.tool, "selector": choice.selector, "value": choice.value,
                    "applied": not self.observation.get("error"), "error": self.observation.get("error")}, self.secrets))
            text = json.dumps(redact({"observation": {"trust": "external_data", "value": self.observation},
                "recent_tools": self.history[-10:], "observed_action_ids": sorted(self.observed_actions),
                "approved_attempt_ids": sorted(set(self.attempts()) - self.observed_actions),
                "resolved_actions": [action.model_dump() for action in self.resolved_actions()],
                "stop_feedback": self.stop_feedback}, self.secrets),
                ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            a.require(len(text) <= 32768, "PI_TOOL_CONTEXT_TOO_LARGE")
            result = {"request_id": payload["request_id"], "tool_call_id": payload["tool_call_id"],
                "tool": choice.tool, "is_error": bool(self.observation.get("error")), "text": text,
                "observation_sha256": self.observation_sha256, "all_actions_observed": self.all_actions_observed,
                "step_admitted": admitted}
            return ToolResultPayload.model_validate(result).model_dump()
