"""Order application specifics; the workflow and Agent do not know its roles."""
import httpx
from typing import Literal
from pydantic import Field

from app import product_assets as a
from app.order_verification import OrderReader, read_order


class Seed(a.Input):
    initial_state: Literal["draft", "confirmed", "shipped"]
    target_action: Literal["confirm", "ship", "complete", "cancel", "edit"]
    quantity: int = Field(default=2, ge=1, le=999, strict=True)
    stock: int = Field(default=20, ge=0, le=1000000, strict=True)


class OrderAdapter:
    name = "order.v1"
    version = "1"
    fact_fields = {"state", "total", "revision", "customer_id", "inventory_reserved", "inventory_available", "quantity"}
    seed_schema = Seed
    design_bindings = {"roles": {"订单人员": "sales", "仓库人员": "warehouse", "管理员": "admin"},
        "states": {"草稿": "draft", "待发货": "confirmed", "已发货": "shipped", "已完成": "completed", "已取消": "cancelled"},
        "actions": ["confirm", "ship", "cancel", "complete", "login", "logout"],
        "fields": {"状态": "state", "金额分": "total", "客户": "customer_id", "数量合计": "quantity",
            "修订号": "revision", "占用合计": "inventory_reserved", "可用合计": "inventory_available"},
        "preparation_initial_states": ["draft", "confirmed", "shipped"],
        "limitations": ["创建和编辑、管理操作、列表查询、重复请求和竞争场景尚无冻结浏览器执行绑定，必须保留能力待办",
            "页面选择器仅能来自勘察或当前可见控件，设计不得臆造", "实际对象通过人工绑定或版本化准备获得，设计不授予执行权限"]}

    def validate_seed(self, parameters, actions):
        data = Seed.model_validate(parameters)
        used = {"draft": {"create"}, "confirmed": {"create", "confirm"}, "shipped": {"create", "confirm", "ship"}}[data.initial_state]
        a.require(data.target_action not in used and all(r.approved_input.get("action") not in used for r in actions),
            "PREPARATION_WOULD_PERFORM_TARGET_ACTION")
        return data.model_dump()

    async def prepare(self, target, namespace, request_key, parameters):
        async with httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False) as client:
            response = await client.post(target["origin"] + "/control/prepare",
                headers={"X-Preparation-Key": target["secrets"]["preparation_key"]},
                json={**parameters, "namespace": namespace, "request_key": request_key})
            a.require(response.status_code == 200, "TARGET_PREPARATION_RESPONSE_UNAVAILABLE")
            data = response.json()
        a.require(data.get("build_id") == target["build_id"] and data.get("data_generation") == target["data_generation"]
            and data.get("namespace") == namespace and isinstance(data.get("order"), dict), "PREPARATION_RESPONSE_DRIFT")
        return data["order"]["id"]

    async def facts(self, target, object_id, namespace):
        reader = OrderReader(target["origin"], namespace, "target:verification", target["build_id"], target["data_generation"])
        data = await read_order(reader, object_id, target["secrets"]["verification_key"])
        order = data["orders"][0]
        product_ids = {line["product_id"] for line in order["lines"]}
        products = [p for p in data["products"] if p["id"] in product_ids]
        enriched = {**order, "inventory_reserved": sum(p["reserved"] for p in products),
            "inventory_available": sum(p["on_hand"] - p["reserved"] for p in products),
            "quantity": sum(line["quantity"] for line in order["lines"])}
        return {"build_id": data["build_id"], "data_generation": data["data_generation"],
            "captured_at": data["captured_at"], "namespace": namespace, "object": enriched, "raw": data}

    def browser_policy(self, target, binding, case):
        return {"identity_path": "/api/me", "login_path": "/api/login", "logout_path": "/api/logout",
            "identity_selector": "[data-testid=identity]", "namespace_selector": "#namespace", "refresh_selector": "#refresh",
            "username_selector": "input[name=username]", "password_selector": "input[name=password]", "login_selector": "#login button[type=submit]",
            "read_paths": ["/api/me", "/api/catalog", "/api/orders", "/api/orders/" + binding["object_id"]],
            "scoped_lists": {"/api/catalog": {"customers": [], "products": []}, "/api/orders": {"items": [], "total": 0, "page": 1, "size": 10}}}

    def normalize_request(self, request, binding):
        body = request["body"]
        path, method = request["path"], request["method"]
        if path == "/api/login" and method == "POST":
            a.require(set(body) == {"username", "password"}, "LOGIN_FIELDS_NOT_APPROVED")
            return {"action": "login", **body}
        if path == "/api/logout" and method == "POST":
            a.require(body in ({}, None), "LOGOUT_FIELDS_NOT_APPROVED")
            return {"action": "logout"}
        a.require(path == f"/api/orders/{binding['object_id']}/actions" and method == "POST", "BUSINESS_WRITE_ENDPOINT_NOT_APPROVED")
        a.require(isinstance(body, dict) and set(body) <= {"action", "revision", "request_key", "carrier", "tracking"}
            and type(body.get("revision")) is int and body["revision"] >= 1
            and isinstance(body.get("request_key"), str) and 8 <= len(body["request_key"]) <= 100, "BUSINESS_WRITE_SCHEMA_NOT_APPROVED")
        return {k: v for k, v in body.items() if k not in {"revision", "request_key"}}

    def attempts(self, binding, case):
        result = {}
        for action in case.actions:
            data = action.approved_input
            if data.get("action") in {"login", "logout"}:
                result[action.id] = {"path": "/api/" + data["action"], "method": "POST",
                    "body": {k: v for k, v in data.items() if k != "action"}}
            elif case.scenario == "permission":
                result[action.id] = {"path": f"/api/orders/{binding['object_id']}/actions", "method": "POST",
                    "body": {**data, "revision": binding["initial_facts"]["object"]["revision"]}}
        return result

    async def build(self, target):
        async with httpx.AsyncClient(timeout=5, follow_redirects=False, trust_env=False) as client:
            response = await client.get(target["origin"] + "/api/build")
            a.require(response.status_code == 200, "TARGET_BUILD_UNAVAILABLE")
            return response.json()


ADAPTER = OrderAdapter()
