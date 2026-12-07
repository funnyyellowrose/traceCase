"""Versioned, supervised regression paths derived from successful Pi runs."""
import re

from pydantic import Field
from sqlalchemy import select

from app import defect_lifecycle as decisions, product_assets as a, workflows as w
from app.db import db_session
from app.models import DeliveryDecision, WorkflowEvent
from app.redaction import redact

CANDIDATE = "regression-script-draft"
APPROVED = "regression-script-approved"
# Portable CSS limited to stable identifiers and named controls. Playwright
# strict mode rejects a selector that resolves to multiple controls at execution.
NAME = r"[A-Za-z_][A-Za-z0-9_-]{0,63}"
SELECTOR = re.compile(rf'(?:#{NAME}(?: (?:input|select|button|textarea))?|(?:input|select|button|textarea))'
                      rf'(?:\[(?:name|type|data-action)="{NAME}"\])?|\[data-action="{NAME}"\]')


class SaveInput(a.Input):
    request_key: str = Field(min_length=8, max_length=100)


class ApprovalInput(SaveInput):
    validation_stage_id: str


def leaves(value, path=()):
    if isinstance(value, dict) and "$binding" in value:
        yield path, value
    elif isinstance(value, dict):
        for key, child in value.items():
            if key not in {"password", "username", "request_key", "token", "secret"} and not key.startswith("$"):
                yield from leaves(child, (*path, key))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from leaves(child, (*path, index))
    elif type(value) in (str, int, float):
        yield path, value


def parameter(value, bound):
    from app.case_semantics import resolve
    if isinstance(value, dict):
        spec = bound.specs.get(value.get("$binding"))
        a.require(spec and spec.source not in {"request_key", "ui_request_key"}, "SCRIPT_VALUE_NOT_REUSABLE")
        value = resolve(value, bound.specs, bound.initial, bound.responses, bound.inputs, dict(bound.generated))
    return str(value)


def portable_step(request, case, binding, secrets, observation, bound):
    from app.pi_jev_tools import choice_from_request
    choice = choice_from_request(request["tool"], request["arguments"])
    arguments = {k: v for k, v in request["arguments"].items() if k != "value"}
    step = {"tool": choice.tool, "arguments": arguments}
    if choice.selector:
        selector = choice.selector
        if selector == f'[data-order="{binding["object_id"]}"]':
            arguments.pop("selector")
            step["order_selector"] = True
        else:
            # Pi may use an observed DOM path. Prefer an explicit stable id
            # from that same observation if the original path is positional.
            if not SELECTOR.fullmatch(selector):
                matches = [c for c in observation.get("controls", []) if c.get("selector") == selector]
                if len(matches) == 1 and re.fullmatch(NAME, matches[0].get("id", "")):
                    selector = "#" + matches[0]["id"]
            if not SELECTOR.fullmatch(selector) or redact(selector, secrets) != selector:
                return None
            arguments["selector"] = selector
    if choice.value is not None:
        if redact(choice.value, secrets) != choice.value:
            return None
        sources = []
        for action in case.actions:
            for path, template in leaves(action.approved_input.get("body", {})):
                try:
                    value = parameter(template, bound)
                except a.DeliveryError:
                    continue
                if value == choice.value:
                    sources.append({"action": action.id, "path": list(path)})
        if len(sources) != 1:
            return None
        step["value_from"] = sources[0]
    return step


def arguments_for(step, case, binding, bound):
    arguments = dict(step["arguments"])
    if step.get("order_selector"):
        oid = binding["object_id"]
        a.require(re.fullmatch(r"[A-Za-z0-9_-]{1,100}", oid), "SCRIPT_OBJECT_SELECTOR_INVALID")
        arguments["selector"] = f'[data-order="{oid}"]'
    if "value_from" in step:
        ref = step["value_from"]
        action = next(item for item in case.actions if item.id == ref["action"])
        value = action.approved_input["body"]
        for key in ref["path"]:
            value = value[key]
        arguments["value"] = parameter(value, bound)
    return arguments


async def load(session, pid, script_id):
    script = await session.get(DeliveryDecision, script_id)
    a.require(script and script.project_id == pid and script.payload.get("kind") in {CANDIDATE, APPROVED}
              and script.subject.startswith(script.payload["kind"] + ":"),
              "REGRESSION_SCRIPT_NOT_FOUND", 404)
    a.require(script.sha256 == a.digest(script.payload), "REGRESSION_SCRIPT_CHANGED")
    return script


async def passed_work(session, pid, sid):
    task, _ = await w.stage(session, pid, sid)
    a.require(task.work_project_id == pid and task.mode == "execute" and task.state == "completed"
              and task.work_descriptor and not task.work_descriptor.get("fixture")
              and task.work_sha256 == a.digest(task.work_descriptor)
              and (task.work_result or {}).get("status") == "passed", "SCRIPT_REQUIRES_PASSED_EXECUTION")
    return task


async def save(session, pid, sid, body, actor):
    await a.lock_scope(session, pid)
    key = CANDIDATE + ":" + sid
    old, fingerprint = await decisions.prior(session, pid, key, body, actor)
    if old:
        return old
    task = await passed_work(session, pid, sid)
    events = await session.scalars(select(WorkflowEvent).where(WorkflowEvent.stage_id == sid,
        WorkflowEvent.event == "regression_path_observed"))
    rows = [event for event in events if event.data["attempt"] == task.attempt]
    a.require(len(rows) == 1 and rows[0].data["steps"], "REGRESSION_PATH_UNAVAILABLE")
    return await decisions.record(session, pid, key, body, actor, fingerprint, kind=CANDIDATE, source_stage=sid,
        case_version_id=task.work_case_version_id, target_id=task.work_descriptor["target_id"],
        source_namespace=task.work_descriptor["namespace"], steps=rows[0].data["steps"])


async def approve(session, pid, script_id, body, actor):
    await a.lock_scope(session, pid)
    key = APPROVED + ":" + script_id
    old, fingerprint = await decisions.prior(session, pid, key, body, actor)
    if old:
        return old
    script = await load(session, pid, script_id)
    task = await passed_work(session, pid, body.validation_stage_id)
    data = script.payload
    a.require(data["kind"] == CANDIDATE and task.work_descriptor.get("regression_script_id") == script_id
              and task.work_descriptor.get("script_trial") is True
              and task.work_case_version_id == data["case_version_id"]
              and task.work_descriptor["target_id"] == data["target_id"]
              and task.work_descriptor["namespace"] != data["source_namespace"], "SCRIPT_VALIDATION_REQUIRED")
    return await decisions.record(session, pid, key, body, actor, fingerprint, kind=APPROVED, candidate_id=script.id,
        **{k: data[k] for k in ("source_stage", "case_version_id", "target_id", "source_namespace", "steps")})


async def check_binding(session, pid, script_id, trial, case_id, target_id, namespace):
    script = await load(session, pid, script_id)
    data = script.payload
    a.require(data["kind"] == (CANDIDATE if trial else APPROVED), "SCRIPT_APPROVAL_MODE_MISMATCH")
    a.require((data["case_version_id"], data["target_id"]) == (case_id, target_id), "SCRIPT_SCOPE_CHANGED")
    a.require(not trial or data["source_namespace"] != namespace, "SCRIPT_TRIAL_REQUIRES_FRESH_NAMESPACE")
    return data


async def decide(*, pid, sid, owner, case, binding, bound_actions, attempts, observed_actions,
                 browser, on_event, observation, account, **kwargs):
    from app import execution_admission, execution_runtime, pi_jev_protocol as protocol
    from app.pi_jev_tools import OperationTools, known_binding_values
    async with db_session(fenced=False) as session:
        work, task, flow, *_ = await execution_runtime.validate(session, pid, sid)
        w.owned(task, owner)
        descriptor = work.work_descriptor
        data = await check_binding(session, pid, descriptor["regression_script_id"], descriptor["script_trial"],
                                   work.work_case_version_id, descriptor["target_id"], descriptor["namespace"])
        scope = {"profile":"workflow_operation", "project_id":pid, "workflow_id":flow.id, "stage_id":sid,
                 "owner":owner, "attempt":task.attempt, "contract_sha256":task.contract_sha256,
                 "runtime_sha256":a.digest(execution_admission.runtime_identity())}
        w.event(session, flow, "regression_script_started", "system:operation",
                {"script_id": descriptor["regression_script_id"], "attempt":task.attempt}, task)
    tools = OperationTools(scope, case, observation, binding=binding, attempts=attempts,
        resolved_actions=bound_actions.ready, observed_actions=observed_actions, browser=browser, on_event=on_event,
        secrets=(account["username"], account["password"]), resolved_values=lambda: known_binding_values(bound_actions))
    for index, step in enumerate(data["steps"]):
        candidate = {"tool":step["tool"], "arguments":arguments_for(step, case, binding, bound_actions)}
        result = await tools({**candidate, "request_id":f"script-{index}", "tool_call_id":f"step-{index}",
            "candidate_sha256":protocol.digest(candidate), "observation_sha256":tools.observation_sha256})
        a.require(not result["is_error"], "REGRESSION_SCRIPT_STEP_FAILED")
    a.require(tools.all_actions_observed, "REGRESSION_SCRIPT_INCOMPLETE")
    return tools.observation
