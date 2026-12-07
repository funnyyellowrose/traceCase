"""Request-bound group verification; a start barrier alone proves no overlap."""
import json

from app.product_assets import require, digest


def stored_evidence(row):
    from app.delivery_verification import Evidence
    require(row.sha256 == digest(row.payload), "COMPETITION_EVIDENCE_CORRUPT")
    event = Evidence.model_validate(row.payload)
    require(event.sha256 == digest(event.model_dump(mode="json", exclude={"sha256"})), "COMPETITION_EVIDENCE_CORRUPT")
    return event


def evaluate(before, after, members, traces, group_id, build_id):
    checks = {}
    try:
        require(len(members) == 2 and len(traces) == 2, "COMPETITION_EVIDENCE_INCOMPLETE")
        require(len({m["account"] for m in members}) == 2 and len({m["object_id"] for m in members}) == 2,
            "COMPETITION_IDENTITIES_OR_OBJECTS_NOT_INDEPENDENT")
        products = {p["id"]: p for p in before["products"]}
        orders = {o["id"]: o for o in before["orders"]}
        customers = {c["id"]: c for c in before["customers"]}
        requested = []
        for member in members:
            order = orders[member["object_id"]]
            body = member["input"]["body"]
            require(member["input"]["path"] == f"/api/orders/{order['id']}/actions"
                and member["input"]["method"] == "POST" and body.get("action") == "confirm"
                and type(body.get("revision")) is int and body["revision"] == order["revision"]
                and isinstance(body.get("request_key"), str) and 8 <= len(body["request_key"]) <= 100
                and order["state"] == "draft" and customers[order["customer_id"]]["active"], "COMPETITION_REQUEST_NOT_LEGITIMATE")
            quantities = {}
            for line in order["lines"]:
                quantity = line["quantity"]
                require(type(quantity) is int and quantity > 0 and products[line["product_id"]]["active"], "COMPETITION_REQUEST_NOT_LEGITIMATE")
                quantities[line["product_id"]] = quantities.get(line["product_id"], 0) + quantity
            require(bool(quantities) and all(q <= products[pid]["on_hand"] - products[pid]["reserved"] for pid, q in quantities.items()),
                "COMPETITION_INDIVIDUALLY_INSUFFICIENT")
            requested.append(quantities)
            trace = next(t for t in traces if t["correlation"] == member["action_record_id"])
            require(trace["group_id"] == group_id and trace["build_id"] == build_id and trace["scope_valid"] is True
                and trace["identity"]["username"] == member["account"] and trace["payload_sha256"] == digest(body)
                and trace["path"] == member["input"]["path"] and trace["method"] == "POST"
                and trace["status"] == member["status"], "COMPETITION_TRACE_NOT_BOUND")
            require(type(member["sent_ns"]) is int and type(member["received_ns"]) is int
                and member["sent_ns"] < member["received_ns"] and trace["received_ns"] < trace["ended_ns"], "COMPETITION_CLOCK_EVIDENCE_INVALID")
        require(any(sum(q.get(pid, 0) for q in requested) > products[pid]["on_hand"] - products[pid]["reserved"] for pid in products),
            "COMPETITION_COMBINED_STOCK_NOT_INSUFFICIENT")
        checks["legitimate_independent_requests"] = True
        require(max(m["sent_ns"] for m in members) < min(m["received_ns"] for m in members)
            and max(t["received_ns"] for t in traces) < min(t["ended_ns"] for t in traces), "COMPETITION_ACTUAL_OVERLAP_MISSING")
        checks["actual_client_and_server_overlap"] = True
        successes = [index for index, member in enumerate(members) if 200 <= member["status"] < 300]
        checks["exactly_one_success"] = len(successes) == 1
        if len(successes) != 1:
            return {"status": "assertion_failed", "reason": "COMPETITION_EXPECTED_EXACTLY_ONE_SUCCESS", "checks": checks}
        winner = successes[0]
        loser = members[1 - winner]
        checks["inventory_competition_rejection"] = loser["status"] == 409 and json.loads(loser["response"] ).get("detail") == "INSUFFICIENT_STOCK"
        resulting = {order["id"]: order for order in after["orders"]}
        checks["failed_order_unchanged"] = digest(resulting[loser["object_id"]]) == digest(orders[loser["object_id"]])
        won_before = orders[members[winner]["object_id"]]
        won_after = resulting[members[winner]["object_id"]]
        checks["winner_confirmed_once"] = (won_after["state"] == "confirmed" and won_after["revision"] == won_before["revision"] + 1
            and len(won_after["audit"]) == len(won_before["audit"]) + 1 and won_after["lines"] == won_before["lines"]
            and won_after["total"] == won_before["total"] and won_after["customer_id"] == won_before["customer_id"])
        checks["inventory_exact_no_partial_reservation"] = (len(after["products"]) == len(products) and all(
            digest(p) == digest({**products[p["id"]], "reserved": products[p["id"]]["reserved"] + requested[winner].get(p["id"], 0)})
            for p in after["products"]))
        checks["no_other_order_changes"] = set(resulting) == set(orders) and all(digest(order) == digest(resulting[oid])
            for oid, order in orders.items() if oid != won_before["id"])
        passed = all(checks.values())
        return {"status": "passed" if passed else "assertion_failed", "reason": "COMPETITION_VERIFIED" if passed else "COMPETITION_BUSINESS_INVARIANT_FAILED", "checks": checks}
    except (ValueError, KeyError, TypeError, StopIteration, AttributeError) as exc:
        return {"status": "insufficient_evidence", "reason": str(exc)[:200], "checks": checks}


async def record(session, pid, flow_id, group_key):
    import httpx
    from sqlalchemy import select
    from app import product_assets as a
    from app.models import ExecutionFlow, ExecutionNode, ExecutionBinding, ExecutionEvidence, PlanCheck, WorkflowStage
    from app.execution_targets import load, select_account
    from app.test_design import Flow
    await a.lock_scope(session, pid)
    flow = await session.get(ExecutionFlow, flow_id)
    require(flow is not None and flow.project_id == pid, "FLOW_NOT_IN_PROJECT", 404)
    graph = Flow.model_validate(flow.descriptor["graph"])
    group = next((g for g in graph.competition_groups if g.key == group_key and g.request_action_ids), None)
    require(group is not None, "REQUEST_COMPETITION_NOT_DECLARED", 422)
    _, adapter, target = await load(session, pid, flow.descriptor["target_id"])
    require(target["adapter"] == "order.v3", "COMPETITION_VERIFIER_NOT_INSTALLED", 422)
    group_id = flow.id + ":" + group.key
    nodes = list(await session.scalars(select(ExecutionNode).where(ExecutionNode.flow_id == flow.id, ExecutionNode.key.in_(group.participants))))
    require(len(nodes) == 2, "COMPETITION_MEMBERS_MISSING")
    members, namespaces, before_values, evidence_ids = [], set(), [], []
    for node in nodes:
        spec = next(n for n in graph.nodes if n.key == node.key)
        binding = await session.get(ExecutionBinding, node.binding_ids[0])
        task = await session.get(WorkflowStage, node.stage_id)
        require(task is not None and binding is not None, "COMPETITION_MEMBER_MISSING")
        namespaces.add(binding.namespace)
        events = []
        for row in await session.scalars(select(ExecutionEvidence).where(ExecutionEvidence.stage_id == node.stage_id)):
            event = stored_evidence(row)
            require(event.scope.plan_id == flow.plan_id and event.scope.object_id == binding.object_id
                and event.scope.task_id == node.stage_id and event.scope.attempt == task.attempt
                and event.scope.build_id == target["build_id"], "COMPETITION_EVIDENCE_SCOPE_INVALID")
            events.append(event)
        action = [e for e in events if e.phase == "action" and e.source == "browser" and e.content.get("action_id") == group.request_action_ids[node.key]]
        initial = [e for e in events if e.phase == "initial" and e.content.get("verified") is True]
        require(len(action) == len(initial) == 1, "COMPETITION_EVIDENCE_INCOMPLETE")
        content = action[0].content
        require(content.get("response_body_complete") is True and content.get("reached_website") is True, "COMPETITION_RESPONSE_INCOMPLETE")
        before_values.append(initial[0].content["initial_facts"]["raw"])
        evidence_ids.extend([initial[0].id, action[0].id])
        members.append({"account": select_account(target, spec.role, spec.account_ref)["username"], "object_id": binding.object_id,
            "action_record_id": content["action_record_id"], "input": content["resolved_input"], "status": content["http_status"],
            "response": content["response_body"], "sent_ns": content.get("sent_ns"), "received_ns": content.get("received_ns")})
    require(len(namespaces) == 1 and all(digest({k: value[k] for k in ("orders", "products", "customers")}) ==
        digest({k: before_values[0][k] for k in ("orders", "products", "customers")}) for value in before_values), "COMPETITION_INITIAL_FACTS_NOT_SHARED")
    namespace = next(iter(namespaces))
    after = await adapter.facts(target, "catalog", namespace)
    async with httpx.AsyncClient(timeout=10, trust_env=False, follow_redirects=False) as client:
        response = await client.get(target["origin"] + "/control/execution-trace", params={"namespace": namespace, "group_id": group_id},
            headers={"X-Verification-Key": target["secrets"]["verification_key"]})
    require(response.status_code == 200 and len(response.content) <= 200000, "COMPETITION_TRACE_UNAVAILABLE")
    trace = response.json()
    require(trace.get("build_id") == target["build_id"] and trace.get("namespace") == namespace and trace.get("group_id") == group_id,
        "COMPETITION_TRACE_SCOPE_INVALID")
    verdict = evaluate(before_values[0], after["raw"], members, trace["traces"], group_id, target["build_id"])
    payload = {"phase": "competition", "flow_id": flow.id, "group_id": group_id, "evidence_ids": evidence_ids,
        "members": members, "trace": trace, "before_sha256": digest(before_values[0]), "after": after, **verdict, "formal_passed": False}
    row = PlanCheck(id=a.identity(), plan_id=flow.plan_id, payload=payload, sha256=digest(payload))
    session.add(row)
    await session.flush()
    return {"id": row.id, "sha256": row.sha256, **payload}
