"""Bounded model/Playwright operation with durable intent before every website write."""
import asyncio
import base64
import hashlib
import json
import os
from pathlib import Path
import sys
from typing import Literal

from pydantic import Field, model_validator
from sqlalchemy import select, func

from app import product_assets as a, workflows as w, execution_runtime as runtime, workflow_queue as q
from app.config import get_settings
from app.crypto import encrypt
from app.db import db_session
from app.delivery_verification import Scope, capture
from app.models import ExecutionBinding, WorkflowAction, WorkflowEvent


class Choice(a.Input):
    tool: Literal["observe", "click", "fill", "select", "wait", "attempt", "done"]
    selector: str | None = Field(default=None, max_length=1000)
    value: str | None = Field(default=None, max_length=2000)
    action_id: str | None = Field(default=None, max_length=100)
    timeout_ms: int = Field(default=5000, ge=100, le=10000)

    @model_validator(mode="after")
    def valid(self):
        a.require(self.tool not in {"click", "fill", "select", "wait"} or self.selector and self.selector.strip(), "BROWSER_SELECTOR_REQUIRED")
        a.require(self.tool not in {"fill", "select"} or self.value is not None, "BROWSER_VALUE_REQUIRED")
        a.require(self.tool != "attempt" or self.action_id, "APPROVED_ACTION_ID_REQUIRED")
        return self


def request_identity_allowed(case, identity, username, *, login_request, initial_verified, declared):
    if login_request:
        return True
    if identity is not None:
        return identity.get("role") == case.target_role and identity.get("username") == username
    auth = case.authentication
    return bool(initial_verified and auth.initial_state == "authenticated"
        and auth.expected_transition in {"expiry", "logout"} and not auth.allow_login and not auth.allow_refresh
        and case.scenario in {"negative", "permission"} and declared is not None
        and declared.allowed_branches == ["website_rejection"])


class Browser:
    def __init__(self, process, resource):
        self.process, self.resource = process, resource

    @classmethod
    async def start(cls):
        env = {k: v for k, v in os.environ.items() if k in {"PATH", "LANG", "LC_ALL", "PLAYWRIGHT_BROWSERS_PATH"}}
        env.update(PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
        process = await asyncio.create_subprocess_exec(sys.executable, str(Path(__file__).with_name("delivery_browser.py")),
            env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True, limit=2 * 1024 * 1024 + 1)
        from app.execution_process import ProcessBrowser
        resource = ProcessBrowser(process)
        result = cls(process, resource)
        try:
            ready = await result.read()
            a.require(ready.get("event") == "ready" and ready["pid"] == process.pid, "BROWSER_PROCESS_IDENTITY_INVALID")
        except BaseException:
            await result.close()
            raise
        return result

    async def send(self, body):
        data = json.dumps(body, ensure_ascii=False).encode() + b"\n"
        a.require(len(data) <= 2 * 1024 * 1024, "BROWSER_FRAME_TOO_LARGE")
        self.process.stdin.write(data)
        await self.process.stdin.drain()

    async def read(self):
        data = await asyncio.wait_for(self.process.stdout.readline(), 30)
        a.require(bool(data) and len(data) <= 2 * 1024 * 1024, "BROWSER_PROCESS_DISCONNECTED")
        result = json.loads(data)
        a.require(isinstance(result, dict), "BROWSER_FRAME_INVALID")
        if result.get("event") == "fatal":
            raise a.DeliveryError("BROWSER_PROCESS_FAILED:" + str(result.get("phase")) + ":" + str(result.get("code")))
        return result

    async def request(self, command, on_event):
        await self.send(command)
        while True:
            event = await self.read()
            if event.get("event") == "response":
                return event["result"]
            await on_event(event, self)

    async def close(self):
        # Chromium may live in separate process groups. Freeze the whole
        # discovered tree before killing the driver: driver disconnect alone
        # can release a request paused at the authorization boundary.
        import psutil
        self.resource.discover()
        members = [self.resource.root, *self.resource.children.values()]
        for member in members:
            try:
                member.suspend()
            except psutil.NoSuchProcess:
                pass
        for member in reversed(members):
            try:
                member.kill()
            except psutil.NoSuchProcess:
                pass
        await self.resource.kill()


def object_matches(case, reference, actual):
    return reference == actual or reference == "$object" and any(v.type == "object_id" and v.variable == "object_id" for v in case.data.values())


def facts_evidence(scope, case, adapter, facts, sequence):
    assertions = {}
    for assertion in case.assertions:
        if assertion.type != "business_field":
            continue
        a.require(object_matches(case, assertion.parameters.object, scope.object_id), "BUSINESS_ASSERTION_OBJECT_MISMATCH")
        field = assertion.parameters.field
        a.require(field in adapter.fact_fields, "BUSINESS_FIELD_NOT_SUPPORTED")
        assertions[assertion.id] = {"parameters_sha256": a.digest(assertion.parameters.model_dump()),
            "available": field in facts["object"], "actual": facts["object"].get(field)}
    labels = sorted({label for assertion in case.assertions if assertion.type == "business_field" or
        assertion.type == "structured" and any(ref and ref.source == "result_facts"
            for ref in (assertion.parameters.left, assertion.parameters.right)) for label in assertion.evidence})
    return capture(scope, case, source="business", phase="result", sequence=sequence,
        labels=labels, content={"assertions": assertions, "facts": facts, "fact_captured_at": facts["captured_at"]})


async def step(pid, sid, owner, tool):
    from app import workflow_budget as budget
    async with db_session(fenced=False) as session:
        await q.gate(session)
        task, flow = await w.stage(session, pid, sid)
        w.owned(task, owner)
        scopes = await budget.check(session, flow, task)
        for limit in scopes:
            count = await session.scalar(select(func.count()).select_from(WorkflowEvent).where(
                WorkflowEvent.workflow_id == flow.id, WorkflowEvent.event == "tool_admitted",
                *([WorkflowEvent.stage_id == sid] if limit.stage_id else [])))
            a.require(count < runtime.Limits.model_validate(limit.limits).max_steps, "SHARED_BROWSER_STEP_BUDGET_EXHAUSTED")
        w.event(session, flow, "tool_admitted", "system:browser", {"tool": tool, "attempt": task.attempt}, task)


async def run(pid, sid, owner, *, provider=None, decision_runner=None):
    # Preserve the old internal import path, but every decision uses Pi.
    a.require(provider is None, "LEGACY_DECISION_PROVIDER_RETIRED")
    if decision_runner is None:
        from app.pi_jev_operation import run as pi_run
        return await pi_run(pid, sid, owner)
    from app.execution_preparation import check_initial
    a.require(get_settings().delivery_execution_enabled, "DELIVERY_EXECUTION_DISABLED", 423)
    from app.execution_dag import competition_barrier
    await competition_barrier(pid, sid, owner)
    async with db_session(fenced=False) as session:
        work, task, _, plan, case, adapter, target = await runtime.validate(session, pid, sid,
            capability_kinds={"execution", "verification", "assertion", "evidence", "build"})
        w.owned(task, owner)
        binding = await session.get(ExecutionBinding, work.work_descriptor.get("binding_id"))
        a.require(binding is not None and binding.project_id == pid and binding.target_id == target["id"]
            and binding.plan_id == plan.id and binding.state == "ready" and binding.object_id == work.work_descriptor["object_id"],
            "EXECUTION_BINDING_NOT_READY")
        a.require(not binding.consumers or work.work_descriptor.get("flow_id") and all(k.startswith(work.work_descriptor["flow_id"] + ":") for k in binding.consumers),
            "OBJECT_OWNED_BY_ANOTHER_FLOW")
        previous = list(await session.scalars(select(WorkflowAction).where(WorkflowAction.stage_id == sid)))
        a.require(not any(action.state not in {"verified_not_performed"} for action in previous), "PRIOR_ACTION_REQUIRES_READ_ONLY_RECOVERY_NOT_REPLAY")
        a.require(task.attempt == 1 or case.authentication.expected_transition == "none", "AUTHENTICATION_INITIAL_STATE_CANNOT_BE_RECREATED")
        scope = Scope(plan_id=plan.id, case_version_id=work.work_case_version_id, task_id=sid, attempt=task.attempt,
            object_id=binding.object_id, build_id=target["build_id"], data_generation=target["data_generation"])
        bound = {"id": binding.id, "object_id": binding.object_id, "namespace": binding.namespace, "initial_facts": binding.initial_facts}
        orchestration = None
        handoff_action_id = None
        if work.work_descriptor.get("node_id"):
            from app.models import ExecutionFlow, ExecutionNode
            from app.test_design import Flow
            node = await session.get(ExecutionNode, work.work_descriptor["node_id"])
            execution_flow = await session.get(ExecutionFlow, node.flow_id)
            graph = Flow.model_validate(execution_flow.descriptor["graph"])
            declaration = next(spec for spec in graph.nodes if spec.key == node.key)
            handoff_action_id = declaration.created_order_action_id
            orchestration = {"node": node.key, "responsibility": "execute only this node's approved case; other nodes run independently",
                "competition_groups": [{"key": group.key, "participants": group.participants,
                    "this_node_action_id": group.request_action_ids.get(node.key), "coordination": "trusted request barrier"}
                    for group in graph.competition_groups if node.key in group.participants]}
    actual = await adapter.build(target)
    a.require(actual.get("build_id") == scope.build_id and actual.get("data_generation") == scope.data_generation, "ACTUAL_TARGET_DRIFT")
    before = await adapter.facts(target, scope.object_id, bound["namespace"])
    check_initial(case, before, adapter)
    from app.execution_targets import select_account
    account = select_account(target, case.target_role, case.account_ref)
    a.require(account is not None, "EXECUTION_ACCOUNT_NOT_CONFIGURED")
    browser = None
    sequence = 0
    observed_actions, pending = set(), {}
    evidence = []
    from app.case_semantics import BoundActions
    bound_actions = BoundActions(case, {**before["object"], "namespace": bound["namespace"],
        "object_id": scope.object_id, "raw": before.get("raw", {})})

    def attempts():
        ready = bound_actions.ready()
        if case.schema_version == "functional-case-v2":
            ready = [action for action in ready if action.channel == "api"]
        return adapter.attempts(bound, case.model_copy(update={"actions": ready}))

    async def store(item):
        async with db_session(fenced=False) as session:
            await q.gate(session)
            await runtime.persist(session, pid, sid, owner, item)
        evidence.append(item)

    async def on_event(event, child):
        nonlocal sequence
        kind = event.get("event")
        if kind == "write_request":
            request = event["request"]
            try:
                actual = await adapter.build(target)
                a.require(actual.get("build_id") == scope.build_id and actual.get("data_generation") == scope.data_generation,
                    "ACTUAL_TARGET_DRIFT")
                async with db_session(fenced=False) as session:
                    await q.gate(session)
                    await runtime.validate(session, pid, sid, capability_kinds={"execution", "verification", "assertion", "evidence", "build"})
                    identity = request.get("identity")
                    normalized = adapter.normalize_request(request, bound)
                    resolved = bound_actions.match(normalized, request.get("channel"), observed_actions)
                    declared = next((r for r in case.actions if resolved and r.id == resolved.id), None)
                    a.require(declared is not None and declared.id not in observed_actions, "ACTUAL_INPUT_NOT_APPROVED_OR_ALREADY_PERFORMED")
                    a.require(request_identity_allowed(case, identity, account["username"],
                        login_request=request["path"] == adapter.browser_policy(target, bound, case)["login_path"],
                        initial_verified=verified, declared=declared), "ACTUAL_IDENTITY_NOT_APPROVED")
                    a.require(not declared.allowed_object_ids or any(object_matches(case, ref, scope.object_id) for ref in declared.allowed_object_ids), "ACTUAL_OBJECT_NOT_APPROVED")
                    action = await w.begin_action(session, pid, sid, owner, declared.id, declared.approved_input)
                    task, flow = await w.stage(session, pid, sid)
                    safe_request = {k: v for k, v in request.items() if k != "body"}
                    # Passwords never enter ordinary events; exact payload is bound by digest.
                    w.event(session, flow, "actual_business_request", "system:browser", {"action_record_id": action.id,
                        "request": safe_request, "payload_sha256": a.digest(request["body"]), "binding_id": bound["id"],
                        "request_key": (request.get("body") or {}).get("request_key"),
                        "resolved_input_encrypted": encrypt(json.dumps(resolved.approved_input, ensure_ascii=False)),
                        "resolved_input_sha256": a.digest(resolved.approved_input)}, task)
                    aid = action.id
                    pending[aid] = declared
                from app.execution_dag import request_barrier
                competition_group = await request_barrier(pid, sid, owner, declared.id, aid)
                await child.send({"allow": True, "action_record_id": aid, "competition_group": competition_group})
            except a.DeliveryError as error:
                await child.send({"allow": False, "reason": str(error)[:200]})
        elif kind == "write_result":
            aid = event["action_record_id"]
            declared = pending.get(aid)
            a.require(declared is not None, "UNKNOWN_ACTION_RESPONSE")
            status = event["status"]
            branch = "success" if 200 <= status < 300 else "website_rejection" if 400 <= status < 500 else "unknown"
            a.require(branch != "unknown", "BUSINESS_WRITE_OUTCOME_UNKNOWN")
            a.require(event.get("body_complete", False), "BUSINESS_RESPONSE_EVIDENCE_TRUNCATED")
            policy = adapter.browser_policy(target, bound, case)
            authentication = event["request"]["path"] in {policy["login_path"], policy["logout_path"]}
            from app.redaction import redact
            sequence += 1
            item = capture(scope, case, source="browser", phase="action", sequence=sequence,
                labels=declared.evidence_required, content={"action_id": declared.id, "outcome": "observed",
                    "action_record_id": aid, "sent_ns": event.get("sent_ns"), "received_ns": event.get("received_ns"),
                    "identity": case.target_role, "identity_actual": event["request"].get("identity"),
                    "input": redact(declared.approved_input) if authentication else declared.approved_input,
                    "input_sha256": a.digest(declared.approved_input), "branch": branch, "http_status": status,
                    "channel": event["request"].get("channel"),
                    "account_ref": case.account_ref, "session_ref": f"{sid}:{scope.attempt}",
                    "resolved_input": redact(bound_actions.cache[declared.id]) if authentication else bound_actions.cache[declared.id],
                    "response_sha256": a.digest(event["body"]),
                    "response_body": None if authentication else event["body"],
                    "wire_encrypted": None if authentication else encrypt(json.dumps(event["wire"], ensure_ascii=False)),
                    "response_body_complete": not authentication, "reached_website": True})
            await store(item)
            async with db_session(fenced=False) as session:
                await q.gate(session)
                task, _ = await w.stage(session, pid, sid)
                w.owned(task, owner)
                action = await session.get(WorkflowAction, aid)
                a.require(action.state == "intent", "LATE_ACTION_RESULT_REJECTED")
                action.state, action.evidence, action.protected = "confirmed", [item.id], False
                action.revision += 1
            observed_actions.add(declared.id)
            try:
                response_value = json.loads(event["body"]) if not authentication else None
            except ValueError:
                response_value = None
            if (branch == "success" and hasattr(adapter, "created_object")
                    and bound_actions.cache[declared.id].get("path") == "/api/orders"
                    and bound_actions.cache[declared.id].get("method") == "POST"):
                created = await adapter.created_object(target, bound, response_value)
                if created:
                    async with db_session(fenced=False) as session:
                        await q.gate(session)
                        task, flow = await w.stage(session, pid, sid)
                        w.owned(task, owner)
                        binding = await session.get(ExecutionBinding, bound["id"])
                        from app.execution_preparation import history as binding_history
                        binding_history(binding, "runtime_object_verified", action_id=declared.id,
                            evidence_id=item.id, object_id=created["id"], namespace=bound["namespace"],
                            consumer_stage_id=sid, facts_sha256=a.digest(created))
                        binding.revision += 1
                        w.event(session, flow, "runtime_object_verified", "system:operation", {
                            "binding_id": binding.id, "object_id": created["id"], "evidence_id": item.id}, task)
                    bound.setdefault("dynamic_orders", {})[created["id"]] = created
                    if declared.id == handoff_action_id:
                        a.require("created_handoff_id" not in bound, "FLOW_CREATED_ORDER_ALREADY_OBSERVED")
                        bound["created_handoff_id"] = created["id"]
            bound_actions.observed(declared.id, response_value)
            await child.send({"recorded": True})
        elif kind == "write_unknown":
            raise a.DeliveryError("BUSINESS_WRITE_OUTCOME_UNKNOWN")
        else:
            raise a.DeliveryError("BROWSER_PROTOCOL_EVENT_INVALID")

    verified = False
    try:
        browser = await Browser.start()
        async with db_session(fenced=False) as session:
            work, task, flow, *_ = await runtime.validate(session, pid, sid)
            w.owned(task, owner)
            w.event(session, flow, "browser_process_started", "system:supervisor", {"pid": browser.process.pid,
                "start_time": browser.resource.root.create_time(), "attempt": task.attempt}, task)
        credentials = {k: account[k] for k in ("username", "password")} if case.authentication.initial_state == "authenticated" and case.authentication.allow_login else None
        observation = await browser.request({"origin": target["origin"], "namespace": bound["namespace"],
            "policy": adapter.browser_policy(target, bound, case), "authentication": case.authentication.model_dump(),
            "credentials": credentials, "storage_state": account.get("session_state") if case.authentication.allow_session_reuse else None,
            "attempts": attempts()}, on_event)
        identity = observation.get("identity")
        verified = bool(identity and identity.get("role") == case.target_role and identity.get("username") == account["username"]) if case.authentication.initial_state == "authenticated" else identity is None
        initial_labels = sorted(set(case.initial_evidence) | {label for assertion in case.assertions
            if assertion.type == "structured" and any(ref and ref.source in {"initial_facts", "initial_identity"}
                for ref in (assertion.parameters.left, assertion.parameters.right)) for label in assertion.evidence})
        initial = capture(scope, case, source="browser", phase="initial", sequence=sequence, labels=initial_labels,
            content={"verified": verified, "preconditions": case.preconditions, "authentication": case.authentication.model_dump(),
                "initial_facts": before, "identity": identity})
        await store(initial)
        a.require(verified, "INITIAL_AUTHENTICATION_NOT_PROVEN")
        observation = await decision_runner(pid=pid, sid=sid, owner=owner,
            case=case, binding=bound, bound_actions=bound_actions, attempts=attempts,
            observed_actions=observed_actions, browser=browser, on_event=on_event,
            observation=observation, verified=verified, orchestration=orchestration,
            account=account)
        for collection in case.page_collections:
            a.require(adapter.browser_policy(target, bound, case).get("order_list_collection"), "PAGE_COLLECTION_NOT_INSTALLED")
            a.require(not collection.customer or collection.customer in {row["id"] for row in before["raw"].get("customers", [])},
                "PAGE_COLLECTION_CUSTOMER_OUTSIDE_SCOPE")
            await step(pid, sid, owner, "collect_order_list")
            collected = await browser.request({"tool": "collect_order_list", "declaration": collection.model_dump()}, on_event)
            a.require(not collected.get("error") and collected.get("page_identity_valid") is True, "PAGE_COLLECTION_INCOMPLETE")
            sequence += 1
            labels = sorted({label for assertion in case.assertions if assertion.type == "structured"
                and any(ref and ref.source == "page_collection" and ref.action_id == collection.id
                    for ref in (assertion.parameters.left, assertion.parameters.right)) for label in assertion.evidence})
            await store(capture(scope, case, source="browser", phase="result", sequence=sequence,
                labels=labels, content={"collections": {collection.id: collected}}))
        sequence += 1
        checks = [{**assertion.model_dump(), "parameters_sha256": a.digest(assertion.parameters.model_dump())} for assertion in case.assertions]
        terminal = await browser.request({"tool": "capture", "assertions": checks}, on_event)
        image = base64.b64decode(terminal.pop("screenshot"), validate=True)
        terminal["screenshot_sha256"] = hashlib.sha256(image).hexdigest()
        a.require(len(image) <= 2 * 1024**2 and image.startswith(b"\x89PNG"), "BROWSER_SCREENSHOT_INVALID")
        terminal["screenshot_base64"] = base64.b64encode(image).decode()
        page_labels = sorted({label for assertion in case.assertions if assertion.type != "business_field" for label in assertion.evidence})
        await store(capture(scope, case, source="browser", phase="result", sequence=sequence, labels=page_labels, content=terminal))
        after = await adapter.facts(target, scope.object_id, bound["namespace"])
        sequence += 1
        await store(facts_evidence(scope, case, adapter, after, sequence))
        preserved = all(before["object"].get(k) == after["object"].get(k) for k in case.runtime_checks.unchanged_fields)
        sequence += 1
        await store(capture(scope, case, source="business", phase="result", sequence=sequence, labels=[],
            content={"verified": preserved, "forbidden_effects": case.forbidden_effects,
                "before": {k: before["object"].get(k) for k in case.runtime_checks.unchanged_fields},
                "after": {k: after["object"].get(k) for k in case.runtime_checks.unchanged_fields}}))
        handoff_facts = None
        if handoff_action_id:
            a.require(bound.get("created_handoff_id") in bound.get("dynamic_orders", {}), "FLOW_CREATED_ORDER_NOT_OBSERVED")
            handoff_facts = await adapter.facts(target, bound["created_handoff_id"], bound["namespace"])
            a.require(handoff_facts["object"].get("id") == bound["created_handoff_id"], "FLOW_CREATED_ORDER_READBACK_MISMATCH")
        async with db_session(fenced=False) as session:
            await q.gate(session)
            work, task, flow, *_ = await runtime.validate(session, pid, sid)
            result = await runtime.report(session, pid, sid, owner, scope, case, evidence, request_key=f"operation:{sid}:{task.attempt}")
            from app.execution_dag import finish
            state = "waiting_human" if result["status"] == "insufficient_evidence" else "completed"
            if handoff_facts and result["status"] == "passed":
                binding = await session.get(ExecutionBinding, bound["id"])
                a.require(binding.object_id == scope.object_id, "FLOW_CREATED_ORDER_BINDING_CHANGED")
                from app.execution_preparation import history as binding_history
                binding_history(binding, "created_order_handoff", stage_id=sid, action_id=handoff_action_id,
                    prior_object_id=binding.object_id, object_id=bound["created_handoff_id"],
                    facts_sha256=a.digest(handoff_facts), source_report_id=work.work_result["check_id"])
                binding.object_id, binding.initial_facts = bound["created_handoff_id"], handoff_facts
                binding.revision += 1
            # All required state is archived before another conflicting writer is admitted.
            await finish(session, sid, "completed" if result["status"] == "passed" else "failed" if result["status"] == "assertion_failed" else state,
                evidence_sealed=True)
            await w.transition(session, task, state, "system:operation", flow, expected=task.revision, owner=owner,
                reason=result["reason"], output={"kind": "verification", "content": result, "formal_approval": False})
            binding = await session.get(ExecutionBinding, bound["id"])
            if not work.work_descriptor.get("flow_id"):
                binding.evidence_sealed = True
                binding.consumers = {sid: "completed" if result["status"] == "passed" else "failed"}
        return result
    finally:
        if browser:
            await browser.close()
            async with db_session(fenced=False) as session:
                task, flow = await w.stage(session, pid, sid)
                w.event(session, flow, "browser_process_stopped", "system:supervisor", {"pid": browser.process.pid,
                    "attempt": scope.attempt, "cleanup_confirmed": browser.resource.stopped}, task)
