"""Database-owned DAG dispatch, typed handoff and evidence-aware semantic leases."""
import asyncio
from datetime import UTC, datetime, timedelta

from pydantic import Field
from sqlalchemy import select

from app import product_assets as a, workflows as w, workflow_queue as q, execution_runtime as runtime
from app import execution_admission as gate, execution_targets as targets
from app.config import get_settings
from app.db import db_session
from app.models import (ExecutionFlow, ExecutionNode, ExecutionResource, ExecutionBinding,
    WorkflowStage, WorkflowDispatch)


class FlowInput(a.Input):
    graph_case_version_id: str
    target_id: str
    object_bindings: dict[str, str] = Field(max_length=100)
    fixture: bool = False
    fixture_hold_nodes: list[str] = Field(default_factory=list, max_length=100)
    request_key: str = Field(min_length=8, max_length=100)


class SingleInput(a.Input):
    binding_id: str
    regression_script_id: str | None = Field(default=None, min_length=1, max_length=32)
    script_trial: bool = False
    request_key: str = Field(min_length=8, max_length=100)


async def create_single(session, pid, plan_id, body, actor):
    await q.gate(session)
    selection = {}
    if body.regression_script_id:
        selection = {"regression_script_id": body.regression_script_id, "script_trial": body.script_trial}
    a.require(not body.script_trial or selection, "SCRIPT_TRIAL_REQUIRES_CANDIDATE")
    fingerprint = a.digest({"plan_id": plan_id, "body": {"binding_id":body.binding_id,
        "request_key":body.request_key, **selection}, "actor": actor})
    old = await session.scalar(select(ExecutionFlow).where(ExecutionFlow.request_key == body.request_key))
    if old:
        a.require(old.project_id == pid and old.fingerprint == fingerprint, "IDEMPOTENCY_KEY_REUSED")
        return old
    binding = await session.get(ExecutionBinding, body.binding_id)
    a.require(binding is not None and binding.project_id == pid and binding.plan_id == plan_id
        and binding.state == "ready" and not binding.consumers, "INDEPENDENT_BINDING_NOT_AVAILABLE")
    plan = await gate.load(session, pid, plan_id)
    a.require(not await gate.current_reasons(session, pid, plan.payload), "EXECUTION_PLAN_NOT_ADMISSIBLE")
    selected = next(c for c in plan.payload["cases"] if c["version_id"] == binding.case_version_id)
    case = runtime.w_case(selected["semantics"])
    _, _, target = await targets.load(session, pid, binding.target_id)
    await targets.authorize_case(session, pid, target, binding.case_version_id, case.target_role)
    a.require(case.flow is None, "FLOW_CASE_REQUIRES_EXPLICIT_GRAPH_EXECUTION")
    if selection:
        from app.regression_scripts import check_binding
        await check_binding(session, pid, body.regression_script_id, body.script_trial, binding.case_version_id,
                            binding.target_id, binding.namespace)
    workflow, _ = await w.create(session, pid, w.WorkflowInput(name="Independent reviewed case", input_versions=[binding.case_version_id],
        limits=runtime.Limits.model_validate(plan.payload["limits"]), request_key="single:" + body.request_key), actor)
    graph = {"nodes": [{"key": "case", "role": case.target_role, "case_version_id": binding.case_version_id,
        **({"account_ref": case.account_ref} if case.account_ref else {}),
        "after": [], "produces": {}, "consumes": [], "resources": []}], "retention": [], "competition_groups": []}
    descriptor = {"graph": graph, **selection, "target_id": binding.target_id, "workflow_id": workflow.id, "object_bindings": {},
        "fixture": False, "fixture_hold_nodes": [], "deadline": plan.payload["limits"]["deadline"], "technical_only": target["technical_only"]}
    row = ExecutionFlow(id=a.identity(), project_id=pid, plan_id=plan.id, descriptor=descriptor, sha256=a.digest(descriptor),
        state="active", revision=1, request_key=body.request_key, fingerprint=fingerprint)
    session.add(row)
    await session.flush()
    binding.consumers = {row.id + ":case": "pending"}
    session.add(ExecutionNode(id=a.identity(), flow_id=row.id, key="case", state="waiting", binding_ids=[binding.id], outputs={}, evidence_sealed=False))
    await session.flush()
    await schedule(session)
    return row


async def create(session, pid, plan_id, body, actor):
    await q.gate(session)
    a.require(not body.fixture or get_settings().delivery_queue_fixture_enabled, "DAG_FIXTURE_DISABLED", 423)
    a.require(body.fixture or not body.fixture_hold_nodes, "DAG_FIXTURE_OPTIONS_NOT_ALLOWED")
    fingerprint = a.digest({"body": body.model_dump(), "actor": actor, "plan": plan_id})
    old = await session.scalar(select(ExecutionFlow).where(ExecutionFlow.request_key == body.request_key))
    if old:
        a.require(old.project_id == pid and old.fingerprint == fingerprint, "IDEMPOTENCY_KEY_REUSED")
        return old
    plan = await gate.load(session, pid, plan_id)
    row, _, target = await targets.load(session, pid, body.target_id)
    a.require(row.environment_id == plan.payload["environment"]["id"], "FLOW_TARGET_PLAN_MISMATCH")
    cases = {c["version_id"]: runtime.w_case(c["semantics"]) for c in plan.payload["cases"]}
    graph_case = cases.get(body.graph_case_version_id)
    a.require(graph_case is not None and graph_case.flow is not None, "APPROVED_FLOW_DECLARATION_REQUIRED")
    graph = graph_case.flow
    await targets.authorize_case(session, pid, target, body.graph_case_version_id, graph_case.target_role)
    for node in graph.nodes:
        await targets.authorize_case(session, pid, target, node.case_version_id, node.role)
    a.require(all(n.case_version_id in cases and cases[n.case_version_id].target_role == n.role for n in graph.nodes),
        "FLOW_NODE_CASE_OR_ROLE_MISMATCH")
    a.require(all(n.account_ref == cases[n.case_version_id].account_ref for n in graph.nodes), "FLOW_CASE_ACCOUNT_MISMATCH")
    for node in graph.nodes:
        if node.created_order_action_id:
            actions = [action for action in cases[node.case_version_id].actions if action.id == node.created_order_action_id]
            a.require(len(actions) == 1 and cases[node.case_version_id].schema_version == "functional-case-v2"
                and actions[0].approved_input.get("action") == "http_request"
                and actions[0].approved_input.get("path") == "/api/orders"
                and actions[0].approved_input.get("method") == "POST", "FLOW_CREATED_ORDER_ACTION_INVALID")
    for group in graph.competition_groups:
        if group.request_action_ids:
            specs = [n for n in graph.nodes if n.key in group.participants]
            accounts = [targets.select_account(target, n.role, n.account_ref)["username"] for n in specs]
            a.require(len(set(accounts)) == 2, "COMPETITION_REQUIRES_INDEPENDENT_ACCOUNTS")
            a.require(all(any(action.id == group.request_action_ids[n.key] for action in cases[n.case_version_id].actions)
                for n in specs), "COMPETITION_ACTION_NOT_DECLARED")
    a.require(set(body.fixture_hold_nodes) <= {n.key for n in graph.nodes}, "FLOW_HOLD_NODE_UNKNOWN")
    a.require(not await gate.reasons(session, pid, plan.payload["versions"], historical=plan.payload["historical"]),
        "FLOW_BASIS_NOT_APPROVED")
    workflow, _ = await w.create(session, pid, w.WorkflowInput(name="Technical reviewed DAG", input_versions=list(cases),
        limits=runtime.Limits.model_validate(plan.payload["limits"]), request_key="dag:" + body.request_key), actor)
    descriptor = {"graph": graph.model_dump(), "target_id": row.id, "workflow_id": workflow.id,
        "object_bindings": body.object_bindings, "fixture": body.fixture, "fixture_hold_nodes": body.fixture_hold_nodes,
        "deadline": plan.payload["limits"]["deadline"], "technical_only": target["technical_only"]}
    flow = ExecutionFlow(id=a.identity(), project_id=pid, plan_id=plan.id, descriptor=descriptor,
        sha256=a.digest(descriptor), state="active", revision=1, request_key=body.request_key, fingerprint=fingerprint)
    session.add(flow)
    await session.flush()
    declared_objects = {r.producer + "." + r.field for r in graph.retention}
    a.require(set(body.object_bindings) == declared_objects, "FLOW_OBJECT_BINDINGS_MUST_MATCH_REVIEWED_RETENTION")
    bindings = {}
    for key, bid in body.object_bindings.items():
        binding = await session.get(ExecutionBinding, bid)
        a.require(binding is not None and binding.project_id == pid and binding.plan_id == plan_id
            and binding.target_id == row.id and binding.state == "ready", "FLOW_BINDING_NOT_READY_OR_OUTSIDE_SCOPE")
        a.require(not binding.consumers, "BINDING_ALREADY_HAS_FLOW_OWNER")
        producer, field = key.split(".", 1)
        declaration = next(n for n in graph.nodes if n.key == producer)
        a.require(declaration.produces[field] == "object_id", "FLOW_BOUND_OBJECT_TYPE_MISMATCH")
        retention = next(r for r in graph.retention if r.producer == producer and r.field == field)
        consumers = [producer, *retention.consumers]
        binding.consumers = {flow.id + ":" + consumer: "pending" for consumer in consumers}
        binding.keep_on_failure = retention.keep_on_failure
        bindings[key] = binding
    for node in graph.nodes:
        keys = {r.producer + "." + r.field for r in graph.retention if r.producer == node.key or node.key in r.consumers}
        session.add(ExecutionNode(id=a.identity(), flow_id=flow.id, key=node.key, state="waiting",
            binding_ids=sorted({bindings[k].id for k in keys}), outputs={}, evidence_sealed=False))
    await session.flush()
    return flow


def competition(graph, key):
    matches = [g for g in graph.competition_groups if key in g.participants]
    a.require(len(matches) <= 1, "OVERLAPPING_COMPETITION_GROUPS_NOT_SUPPORTED")
    return matches[0].key if matches else None


async def resources(session, node, flow, target, spec, group):
    keys = []
    for bid in node.binding_ids:
        binding = await session.get(ExecutionBinding, bid)
        a.require(binding.state == "ready", "FLOW_OBJECT_ISOLATED")
        keys.append(("object", a.digest({"origin": target["origin"], "namespace": binding.namespace, "object": binding.object_id})))
    credentials = targets.select_account(target, spec.role, spec.account_ref)
    a.require(credentials is not None, "FLOW_ACCOUNT_NOT_CONFIGURED")
    keys.append(("account", a.digest({"origin": target["origin"], "username": credentials["username"]})))
    for resource in spec.resources:
        keys.append(("node", a.digest({"origin": target["origin"], "resource": resource})))
    for kind, key in keys:
        row = await session.get(ExecutionResource, key)
        if row is None:
            row = ExecutionResource(key=key, kind=kind, owners={})
            session.add(row)
            await session.flush()
        other = {k: v for k, v in row.owners.items() if k != node.id}
        share = kind == "object" and group is not None and all(v["flow_id"] == flow.id and v.get("group") == group for v in other.values())
        if other and not share:
            return False
    for kind, key in keys:
        row = await session.get(ExecutionResource, key)
        row.owners = {**row.owners, node.id: {"flow_id": flow.id, "group": group, "kind": kind}}
        row.updated_at = datetime.now(UTC)
    node.outputs = {**node.outputs, "resource_keys": [key for _, key in keys]}
    return True


async def release(session, node, *, expensive_only=False):
    for row in await session.scalars(select(ExecutionResource)):
        if node.id in row.owners and (not expensive_only or row.kind == "account"):
            row.owners = {k: v for k, v in row.owners.items() if k != node.id}


async def schedule(session):
    current = await q.gate(session)
    if current.configuration["paused"]:
        return
    from app.test_design import Flow
    for flow in await session.scalars(select(ExecutionFlow).where(ExecutionFlow.state == "active").order_by(ExecutionFlow.created_at)):
        a.require(a.digest(flow.descriptor) == flow.sha256, "FLOW_DECLARATION_CHANGED")
        graph = Flow.model_validate(flow.descriptor["graph"])
        nodes = {n.key: n for n in await session.scalars(select(ExecutionNode).where(ExecutionNode.flow_id == flow.id))}
        _, _, target = await targets.load(session, flow.project_id, flow.descriptor["target_id"])
        expired = datetime.fromisoformat(flow.descriptor["deadline"]) <= datetime.now(UTC)
        for spec in graph.nodes:
            node = nodes[spec.key]
            if node.state == "reserved" and node.started_at is None and node.reserved_until and w.utc(node.reserved_until) <= datetime.now(UTC):
                task = await session.get(WorkflowStage, node.stage_id)
                if task.state == "queued":
                    for ticket in await session.scalars(select(WorkflowDispatch).where(WorkflowDispatch.stage_id == task.id,
                            WorkflowDispatch.state.in_(q.UNSTARTED))):
                        ticket.state = "superseded"
                    task.state, task.reason = "cancelled", "RESERVATION_EXPIRED_BEFORE_START"
                    await release(session, node)
                    node.state, node.stage_id = "waiting", None
                    node.outputs = {**node.outputs, "reservation_generation": node.outputs.get("reservation_generation", 0) + 1}
            if node.state != "waiting":
                continue
            if expired:
                node.state, node.reason = "blocked", "FLOW_WAIT_DEADLINE_EXCEEDED"
                continue
            if any(nodes[k].state in {"failed", "blocked", "cancelled", "unknown"} for k in spec.after):
                node.reason = "DEPENDENCY_NOT_SUCCESSFUL"
                continue
            if not all(nodes[k].state == "completed" and nodes[k].evidence_sealed for k in spec.after):
                continue
            if any(binding.field not in nodes[binding.producer].outputs for binding in spec.consumes):
                node.reason = "TYPED_HANDOFF_NOT_AVAILABLE"
                continue
            if spec.key in flow.descriptor["fixture_hold_nodes"] and not node.outputs.get("human_released"):
                node.reason = "HUMAN_RELEASE_REQUIRED"
                continue
            try:
                group = competition(graph, node.key)
                if not await resources(session, node, flow, target, spec, group):
                    node.reason = "SEMANTIC_RESOURCE_BUSY"
                    continue
                a.require(bool(node.binding_ids), "FLOW_NODE_REQUIRES_BOUND_OBJECT")
                binding = await session.get(ExecutionBinding, node.binding_ids[0])
                generation = node.outputs.get("reservation_generation", 0)
                work = await runtime.create(session, flow.project_id, flow.plan_id, runtime.VerifyInput(
                    case_version_id=spec.case_version_id, target_id=flow.descriptor["target_id"], object_id=binding.object_id,
                    namespace=binding.namespace, request_key=f"node:{node.id}:{generation}"), "system:dag", mode="execute",
                    extra={"binding_id": binding.id, "node_id": node.id, "flow_id": flow.id,
                        **({k: flow.descriptor[k] for k in ("regression_script_id", "script_trial")}
                           if "regression_script_id" in flow.descriptor else {}),
                        "workflow_id": flow.descriptor["workflow_id"], "fixture": flow.descriptor["fixture"]})
                from app.design_runtime import enqueue
                await enqueue(session, flow.project_id, work.id)
                node.stage_id, node.state, node.reason = work.id, "reserved", None
                node.reserved_until = min(datetime.fromisoformat(flow.descriptor["deadline"]), datetime.now(UTC) + timedelta(seconds=30))
            except a.DeliveryError as error:
                await release(session, node)
                node.reason = str(error)
        if all(n.state in {"completed", "cancelled"} for n in nodes.values()):
            flow.state = "completed"


async def admitted(session, stage):
    work = await runtime.get_work(session, stage.id)
    if work is None or not work.work_descriptor.get("node_id"):
        return
    node = await session.get(ExecutionNode, work.work_descriptor["node_id"])
    a.require(node.stage_id == stage.id and node.state == "reserved" and node.started_at is None
        and node.reserved_until is not None and w.utc(node.reserved_until) > datetime.now(UTC), "NODE_RESERVATION_NOT_CURRENT")
    node.state, node.started_at = "running", datetime.now(UTC)


async def can_admit(session, stage):
    from app.test_design import Flow
    work = await runtime.get_work(session, stage.id)
    if not work or not work.work_descriptor.get("node_id"):
        return True
    node = await session.get(ExecutionNode, work.work_descriptor["node_id"])
    if node.stage_id != stage.id or node.state != "reserved":
        return False
    for key in node.outputs.get("resource_keys", []):
        row = await session.get(ExecutionResource, key)
        if row is None or node.id not in row.owners:
            return False
    flow = await session.get(ExecutionFlow, node.flow_id)
    graph = Flow.model_validate(flow.descriptor["graph"])
    group = next((g for g in graph.competition_groups if node.key in g.participants), None)
    if group:
        members = list(await session.scalars(select(ExecutionNode).where(ExecutionNode.flow_id == flow.id, ExecutionNode.key.in_(group.participants))))
        if sum(n.state in {"reserved", "running"} for n in members) < group.concurrency_goal:
            return False
    return True


async def finish(session, sid, state, *, evidence_sealed=False, outputs=None):
    work = await runtime.get_work(session, sid)
    if work is None or not work.work_descriptor.get("node_id"):
        return
    node = await session.get(ExecutionNode, work.work_descriptor["node_id"])
    a.require(node.stage_id == sid, "LATE_NODE_OUTPUT_REJECTED")
    node.state, node.evidence_sealed = state, evidence_sealed
    node.outputs = {**node.outputs, **(outputs or {})}
    if state == "completed":
        from app.test_design import Flow
        flow = await session.get(ExecutionFlow, node.flow_id)
        graph = Flow.model_validate(flow.descriptor["graph"])
        spec = next(n for n in graph.nodes if n.key == node.key)
        for field, type_name in spec.produces.items():
            binding_id = flow.descriptor["object_bindings"].get(node.key + "." + field)
            if binding_id:
                binding = await session.get(ExecutionBinding, binding_id)
                value = binding.object_id
                node.outputs = {**node.outputs, field: value}
            else:
                value = node.outputs.get(field)
            valid = {"object_id": lambda v: isinstance(v, str) and bool(v), "string": lambda v: isinstance(v, str),
                "integer": lambda v: type(v) is int, "number": lambda v: type(v) in {int, float}, "boolean": lambda v: type(v) is bool}
            a.require(valid[type_name](value), "FLOW_OUTPUT_TYPE_MISMATCH")
    if state in {"completed", "failed"} and evidence_sealed:
        await release(session, node)
    elif state in {"waiting_human", "blocked"}:
        await release(session, node, expensive_only=True)
    for bid in node.binding_ids:
        binding = await session.get(ExecutionBinding, bid)
        binding.consumers = {**binding.consumers, node.flow_id + ":" + node.key: state}
        # Every required consumer must seal its own evidence, not only the producer.
        related = list(await session.scalars(select(ExecutionNode).where(ExecutionNode.flow_id == node.flow_id)))
        binding.evidence_sealed = all(n.evidence_sealed for n in related if bid in n.binding_ids)


async def competition_barrier(pid, sid, owner):
    from app.test_design import Flow
    for _ in range(100):
        async with db_session(fenced=False) as session:
            task, _ = await w.stage(session, pid, sid)
            w.owned(task, owner)
            work = await runtime.get_work(session, sid)
            if not work or not work.work_descriptor.get("node_id"):
                return
            node = await session.get(ExecutionNode, work.work_descriptor["node_id"])
            flow = await session.get(ExecutionFlow, node.flow_id)
            graph = Flow.model_validate(flow.descriptor["graph"])
            group = next((g for g in graph.competition_groups if node.key in g.participants), None)
            if group is None:
                return
            members = list(await session.scalars(select(ExecutionNode).where(ExecutionNode.flow_id == flow.id,
                ExecutionNode.key.in_(group.participants))))
            a.require(not any(n.state in {"unknown", "failed", "cancelled", "blocked"} for n in members), "COMPETITION_MEMBER_INTERRUPTED")
            if all(n.started_at is not None for n in members):
                return
        await asyncio.sleep(.1)
    raise a.DeliveryError("COMPETITION_OVERLAP_NOT_ESTABLISHED")


async def request_barrier(pid, sid, owner, action_id, action_record_id):
    """Release only the declared competing request, after durable write intent."""
    from app.test_design import Flow
    import time
    group_id = None
    for _ in range(150):
        async with db_session(fenced=False) as session:
            await w.lock_project(session, pid)
            await q.gate(session)
            task, _ = await w.stage(session, pid, sid)
            w.owned(task, owner)
            work = await runtime.get_work(session, sid)
            if not work or not work.work_descriptor.get("node_id"):
                return ""
            node = await session.get(ExecutionNode, work.work_descriptor["node_id"])
            flow = await session.get(ExecutionFlow, node.flow_id)
            graph = Flow.model_validate(flow.descriptor["graph"])
            group = next((g for g in graph.competition_groups if g.request_action_ids.get(node.key) == action_id), None)
            if group is None:
                return ""
            a.require(flow.state == "active", "COMPETITION_FLOW_NOT_ACTIVE")
            group_id = flow.id + ":" + group.key
            previous = node.outputs.get("request_intent")
            a.require(previous is None or previous["action_record_id"] == action_record_id, "COMPETITION_MEMBER_CANNOT_REPLAY")
            node.outputs = {**node.outputs, "request_intent": {"action_id": action_id, "action_record_id": action_record_id,
                "stage_id": sid, "attempt": task.attempt, "group_id": group_id}}
            members = list(await session.scalars(select(ExecutionNode).where(ExecutionNode.flow_id == flow.id,
                ExecutionNode.key.in_(group.participants))))
            a.require(not any(n.state in {"unknown", "failed", "cancelled", "blocked"} for n in members), "COMPETITION_MEMBER_INTERRUPTED")
            ready = len(members) == 2 and all(n.outputs.get("request_intent", {}).get("group_id") == group_id for n in members)
            if ready:
                release_ns = next((n.outputs["request_release_ns"] for n in members if "request_release_ns" in n.outputs), None)
                if release_ns is None:
                    release_ns = time.monotonic_ns() + 300_000_000
                    for member in members:
                        member.outputs = {**member.outputs, "request_release_ns": release_ns}
        if ready:
            await asyncio.sleep(max(0, (release_ns - time.monotonic_ns()) / 1_000_000_000))
            return group_id
        await asyncio.sleep(.1)
    raise a.DeliveryError("COMPETITION_REQUEST_BARRIER_TIMEOUT")


async def fixture(pid, sid, owner):
    a.require(get_settings().delivery_queue_fixture_enabled, "DAG_FIXTURE_DISABLED")
    async with db_session(fenced=False) as session:
        work, task, _, _, _, _, _ = await runtime.validate(session, pid, sid)
        w.owned(task, owner)
        a.require(work.work_descriptor.get("fixture") is True, "DAG_FIXTURE_NOT_GRANTED")
    await competition_barrier(pid, sid, owner)
    await asyncio.sleep(.2)
    async with db_session(fenced=False) as session:
        await q.gate(session)
        task, flow = await w.stage(session, pid, sid)
        w.owned(task, owner)
        node = await session.get(ExecutionNode, work.work_descriptor["node_id"])
        outputs = {"fixture_only": True, "overlap_started_at": node.started_at.isoformat(), "finished_at": datetime.now(UTC).isoformat()}
        await finish(session, sid, "completed", evidence_sealed=True, outputs=outputs)
        await w.transition(session, task, "completed", "system:dag-fixture", flow, expected=task.revision, owner=owner,
            output={"kind": "scheduler_fixture", "formal_approval": False, "business_verdict": None})


async def release_wait(session, pid, fid, key, revision):
    await q.gate(session)
    flow = await session.get(ExecutionFlow, fid)
    a.require(flow is not None and flow.project_id == pid, "FLOW_NOT_IN_PROJECT", 404)
    a.require(flow.revision == revision, "FLOW_REVISION_CONFLICT")
    node = await session.scalar(select(ExecutionNode).where(ExecutionNode.flow_id == fid, ExecutionNode.key == key))
    a.require(node is not None and node.state == "waiting" and node.reason == "HUMAN_RELEASE_REQUIRED", "NODE_NOT_WAITING_HUMAN")
    node.outputs = {**node.outputs, "human_released": True}
    flow.revision += 1
    return flow


async def abandon(session, pid, fid, revision, actor):
    await q.gate(session)
    flow = await session.get(ExecutionFlow, fid)
    a.require(flow is not None and flow.project_id == pid, "FLOW_NOT_IN_PROJECT", 404)
    a.require(flow.revision == revision, "FLOW_REVISION_CONFLICT")
    from app.execution_recovery import require_stopped
    from app.models import WorkflowAction
    nodes = list(await session.scalars(select(ExecutionNode).where(ExecutionNode.flow_id == fid)))
    for node in nodes:
        if node.stage_id:
            task, workflow = await w.stage(session, pid, node.stage_id)
            a.require(task.state != "running", "CANCEL_RUNNING_NODE_BEFORE_ABANDON")
            await require_stopped(session, task)
            protected = await session.scalar(select(WorkflowAction.id).where(WorkflowAction.stage_id == task.id,
                WorkflowAction.protected == True).limit(1))
            if protected:
                await release(session, node, expensive_only=True)
                for ticket in await session.scalars(select(WorkflowDispatch).where(WorkflowDispatch.stage_id == task.id,
                        WorkflowDispatch.state == "unknown")):
                    ticket.payload = {**ticket.payload, "capacity_released_after_stopped": True}
                w.event(session, workflow, "unknown_process_capacity_released", actor, {"flow_id": fid}, task)
                node.state = "unknown"
                continue
            for ticket in await session.scalars(select(WorkflowDispatch).where(WorkflowDispatch.stage_id == task.id,
                WorkflowDispatch.state.in_(q.UNSTARTED))):
                ticket.state = "cancelled"
            if task.state == "queued":
                await w.transition(session, task, "cancelled", actor, workflow, expected=task.revision, reason="FLOW_ABANDONED")
            w.event(session, workflow, "flow_abandoned", actor, {"flow_id": fid}, task)
        await release(session, node)
        node.state = "cancelled"
        for bid in node.binding_ids:
            binding = await session.get(ExecutionBinding, bid)
            binding.consumers = {**binding.consumers, fid + ":" + node.key: "cancelled_no_longer_needed"}
    flow.state, flow.revision = "abandoned", flow.revision + 1
    return flow
