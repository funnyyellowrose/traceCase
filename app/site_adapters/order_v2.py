"""Explicit namespace-bound order requests and catalog-first preparation."""
import json
from typing import Literal

import httpx
from pydantic import Field

from app import product_assets as a
from app.order_verification import OrderReader, read_scope
from app.site_adapters.order import OrderAdapter


class Seed(a.Input):
    initial_state: Literal["catalog", "draft", "confirmed", "shipped"]
    target_action: Literal["create", "confirm", "ship", "complete", "cancel", "edit"]
    quantity: int = Field(default=2, ge=1, le=999, strict=True)
    stock: int = Field(default=20, ge=0, le=1000000, strict=True)


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class OrderAdapterV2(OrderAdapter):
    name = "order.v2"
    version = "2"
    supports_case_v2 = True
    seed_schema = Seed
    fact_fields = OrderAdapter.fact_fields | {"inventory_on_hand", "number", "carrier", "tracking", "order_count",
        "orders_json", "products_json", "customers_json", "line_items_json", "audit_json", "audit_count",
        "created_order_id", "created_order_json"}
    design_bindings = {**OrderAdapter.design_bindings,
        "actions": ["login", "logout", "http_request"],
        "request_contract": {"action": "http_request", "method": "POST|PUT|PATCH|DELETE", "path": "exact bound path",
            "body": "exact reviewed JSON, including revision and request_key; never regenerated"},
        "preparation_initial_states": ["catalog", "draft", "confirmed", "shipped"],
        "catalog_binding": "catalog", "snapshot_encoding": "sorted-key JSON; array order retained",
        "limitations": ["账号维护、多浏览器身份切换和竞争窗口采证尚未提供绑定",
            "负向API请求必须逐次审核精确方法/路径/正文；此适配器不授予执行或审批权限",
            "列表查询和控件定位仍需要对应页面证据；不能由接口绑定推定页面断言可用"]}

    async def created_object(self, target, binding, response):
        a.require(isinstance(response, dict) and isinstance(response.get("id"), str)
            and response.get("namespace") == binding["namespace"], "CREATED_OBJECT_RESPONSE_INVALID")
        facts = await self.facts(target, response["id"], binding["namespace"])
        actual = next((row for row in facts["raw"]["orders"] if row["id"] == response["id"]), None)
        a.require(actual is not None and a.digest(actual) == a.digest(response), "CREATED_OBJECT_READBACK_MISMATCH")
        return actual

    def validate_seed(self, parameters, actions):
        data = Seed.model_validate(parameters)
        used = {"catalog": set(), "draft": {"create"}, "confirmed": {"create", "confirm"},
            "shipped": {"create", "confirm", "ship"}}[data.initial_state]
        a.require(data.target_action not in used, "PREPARATION_WOULD_PERFORM_TARGET_ACTION")
        for action in actions:
            payload = action.approved_input
            name = payload.get("action")
            if name == "http_request":
                path, method = payload.get("path"), payload.get("method")
                name = "create" if path == "/api/orders" and method == "POST" else (
                    payload.get("body", {}).get("action") if isinstance(payload.get("body"), dict) else None)
            a.require(name not in used, "PREPARATION_WOULD_PERFORM_TARGET_ACTION")
        return data.model_dump()

    async def prepare(self, target, namespace, request_key, parameters):
        async with httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False) as client:
            response = await client.post(target["origin"] + "/control/prepare",
                headers={"X-Preparation-Key": target["secrets"]["preparation_key"]},
                json={**parameters, "namespace": namespace, "request_key": request_key})
            a.require(response.status_code == 200, "TARGET_PREPARATION_RESPONSE_UNAVAILABLE")
            data = response.json()
        a.require(data.get("build_id") == target["build_id"] and data.get("data_generation") == target["data_generation"]
            and data.get("namespace") == namespace, "PREPARATION_RESPONSE_DRIFT")
        if parameters["initial_state"] == "catalog":
            a.require(data.get("order") is None and data.get("product_ids") and data.get("customer_id"), "PREPARATION_RESPONSE_DRIFT")
            return "catalog"
        a.require(isinstance(data.get("order"), dict) and isinstance(data["order"].get("id"), str), "PREPARATION_RESPONSE_DRIFT")
        return data["order"]["id"]

    async def facts(self, target, object_id, namespace):
        reader = OrderReader(target["origin"], namespace, "target:verification", target["build_id"], target["data_generation"])
        data = await read_scope(reader, target["secrets"]["verification_key"])
        orders = data["orders"]
        order = next((row for row in orders if row["id"] == object_id), None)
        a.require(object_id == "catalog" or order is not None, "ORDER_READBACK_OBJECT_MISMATCH")
        product_ids = {line["product_id"] for line in order["lines"]} if order else None
        products = [p for p in data["products"] if product_ids is None or p["id"] in product_ids]
        values = {**(order or {"state": "catalog"}),
            "inventory_reserved": sum(p["reserved"] for p in products),
            "inventory_available": sum(p["on_hand"] - p["reserved"] for p in products),
            "inventory_on_hand": sum(p["on_hand"] for p in products),
            "order_count": len(orders), "orders_json": encoded(orders), "products_json": encoded(data["products"])}
        if "customers" in data:
            values["customers_json"] = encoded(data["customers"])
        if order:
            values.update(quantity=sum(line["quantity"] for line in order["lines"]), line_items_json=encoded(order["lines"]),
                audit_json=encoded(order["audit"]), audit_count=len(order["audit"]))
        if object_id == "catalog" and len(orders) == 1:
            values.update(created_order_id=orders[0]["id"], created_order_json=encoded(orders[0]))
        return {"build_id": data["build_id"], "data_generation": data["data_generation"], "captured_at": data["captured_at"],
            "namespace": namespace, "object": values, "raw": data}

    def normalize_request(self, request, binding):
        path, method, body = request["path"], request["method"], request["body"]
        if path in {"/api/login", "/api/logout"}:
            return super().normalize_request(request, binding)
        facts = binding["initial_facts"]["raw"]
        orders = {row["id"] for row in facts["orders"]} | set(binding.get("dynamic_orders", {}))
        products = {row["id"] for row in facts["products"]}
        customers = {row["id"] for row in facts.get("customers", [])}
        allowed = {(f"/api/orders/{oid}", "PUT") for oid in orders}
        allowed |= {(f"/api/orders/{oid}/actions", "POST") for oid in orders}
        allowed |= {(f"/api/products/{pid}", method) for pid in products for method in ("PATCH", "DELETE")}
        allowed |= {(f"/api/customers/{cid}", method) for cid in customers for method in ("PATCH", "DELETE")}
        if path == "/api/orders" and method == "POST":
            a.require(isinstance(body, dict) and body.get("namespace") == binding["namespace"], "CREATE_NAMESPACE_NOT_BOUND")
        else:
            a.require((path, method) in allowed, "BUSINESS_WRITE_ENDPOINT_NOT_APPROVED")
        a.require(body is None or isinstance(body, dict), "BUSINESS_WRITE_SCHEMA_NOT_APPROVED")
        return {"action": "http_request", "method": method, "path": path, "body": body}

    def browser_policy(self, target, binding, case):
        policy = super().browser_policy(target, binding, case)
        # Created IDs are unknown before execution; inspect the trusted response scope.
        return {**policy, "scoped_detail_prefix": "/api/orders/"}

    def attempts(self, binding, case):
        result = super().attempts(binding, case)
        for action in case.actions:
            data = action.approved_input
            if data.get("action") == "http_request":
                request = {k: data[k] for k in ("method", "path", "body")}
                a.require(self.normalize_request(request, binding) == data, "HTTP_ATTEMPT_NOT_BOUND")
                result[action.id] = {**request, "preserve_body": True}
        return result


ADAPTER = OrderAdapterV2()
