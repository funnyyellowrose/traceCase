"""Explicit advanced initial states; old order.v2 preparation stays versioned."""

from typing import Literal
import httpx

from pydantic import Field, StrictInt

from app import product_assets as a
from app.site_adapters.order_v2 import OrderAdapterV2


class Seed(a.Input):
    initial_state: Literal["catalog", "draft", "confirmed", "shipped", "completed", "cancelled"]
    target_action: Literal["create", "confirm", "ship", "complete", "cancel", "edit"]
    quantity: int = Field(default=2, strict=True, ge=1, le=999)
    stock: int = Field(default=20, strict=True, ge=0, le=1_000_000_000)
    line_quantities: list[StrictInt] | None = Field(default=None, min_length=1, max_length=3)
    stock_per_product: list[StrictInt] | None = Field(default=None, min_length=3, max_length=3)
    prices: list[StrictInt] | None = Field(default=None, min_length=3, max_length=3)
    order_count: int = Field(default=1, strict=True, ge=1, le=2)
    reserved_quantity: int = Field(default=0, strict=True, ge=0, le=999)
    product_active: bool = True
    customer_active: bool = True


class OrderAdapterV3(OrderAdapterV2):
    name = "order.v3"
    version = "3"
    seed_schema = Seed
    design_bindings = {
        **OrderAdapterV2.design_bindings,
        "preparation_initial_states": [
            "catalog",
            "draft",
            "confirmed",
            "shipped",
            "completed",
            "cancelled",
        ],
        "preparation_features": [
            "multi_product",
            "shared_stock_pair",
            "existing_reservation",
            "inactive_references",
            "price_snapshot",
        ],
        "page_collections": {"kind": "order-list-ui-v1", "query_fields": ["number", "state", "customer"],
            "page_size": 10, "max_pages": 100, "namespace_bound": True, "dom_response_identity_check": True},
        "preparation_schema": Seed.model_json_schema(),
        "initial_binding_root": "initial facts object with namespace, object_id and raw scope appended",
        "initial_binding_paths": {
            "order_id": ["id"], "revision": ["revision"], "namespace": ["namespace"],
            "customer_id": ["raw", "customers", 0, "id"], "product_id": ["raw", "products", 0, "id"],
            "other_order_id": ["raw", "orders", 1, "id"], "managed_account_id": ["raw", "accounts", 0, "id"],
        },
        "route_templates": {"order.detail": "/api/orders/{id}", "order.actions": "/api/orders/{id}/actions",
            "product.detail": "/api/products/{id}", "customer.detail": "/api/customers/{id}"},
        "runtime_serialization_examples": {
            "generated_request_key": {"name": "request_key", "type": "string", "source": "request_key", "action_id": None, "path": []},
            "transition_input": {"action": "http_request", "method": "POST",
                "path": {"$route": {"name": "order.actions", "id": {"$binding": "order_id"}}},
                "body": {"action": "confirm", "revision": {"$binding": "revision"}, "request_key": {"$binding": "request_key"}}},
            "constraints": "Use path with the exact $route object. There are no route or route_parameters action input fields. Generated request keys have no action_id or source path.",
        },
        "api_contract": {
            "create": {"method": "POST", "path": "/api/orders", "body_fields": ["namespace", "customer_id", "lines", "request_key"]},
            "edit": {"method": "PUT", "route": "order.detail", "body_fields": ["customer_id", "lines", "revision", "request_key"]},
            "transition": {"method": "POST", "route": "order.actions", "body_fields": ["action", "revision", "request_key", "carrier", "tracking"]},
            "product_maintenance": {"method": "PATCH|DELETE", "route": "product.detail"},
            "customer_maintenance": {"method": "PATCH|DELETE", "route": "customer.detail"},
            "account_maintenance": {"method": "PATCH", "path": "exact initial raw.accounts id under /api/users/", "body_fields": ["active", "role"]},
            "line_fields": ["product_id", "quantity"],
            "authentication_actions": ["login", "logout"],
        },
        "installed_protocols": {
            "case": "functional-case-v2", "account_selection": "case.account_ref, otherwise frozen target role account",
            "sessions": "independent browser context per execution node; cross-role work requires an explicit frozen DAG",
            "competition": "explicit competition group, distinct participant accounts, trusted request barrier and group verifier",
            "runtime_bindings": "initial/action_response/action_input/request_key/ui_request_key; exact $binding and registered $route only",
            "structured_assertions": "typed initial/result/action_input/action_response/page_collection references from output_schema",
        },
        "authentication_contract": {
            "actions": {"login": {"action": "login", "username": "exact reviewed account username", "password": "exact reviewed credential; not inferred from role"}, "logout": {"action": "logout"}},
            "identity_assertions": "structured json_equal over initial_identity/result_identity; path [] yields null for unauthenticated state, otherwise identity object fields username and role. No action_id. Initial identity is verified; result identity is captured from /api/me at terminal browser capture, never from a supplement.",
            "capabilities": "Use the installed execution/assertion/evidence/verification bindings; these support identity assertions. There is no separately named session-isolation capability: each execution node owns an independent browser context under installed execution capability. Cross-role/competition still requires a frozen DAG.",
            "limitations": "Do not use action_response for login/logout bodies: authentication payloads are redacted. Identity does not prove protected-resource rejection or old-cookie replay; preserve those independent gaps when required. Credentials must be supplied by actual reviewed input, never invented.",
        },
        "structured_fact_paths": {"order": ["object"], "orders": ["raw", "orders"],
            "products": ["raw", "products"], "customers": ["raw", "customers"], "accounts": ["raw", "accounts"]},
        "inventory_readback_contract": {
            "product_identity": "raw.products[*].id joins object.lines[*].product_id; line quantity is object.lines[*].quantity",
            "product_values": {"on_hand": "integer physical stock", "reserved": "integer reserved stock",
                "available": "derive on_hand minus reserved; no raw available field is promised"},
            "aggregate_scope": "object.inventory_on_hand/reserved/available sum only products referenced by this order's lines; for catalog they sum all namespace products",
            "preservation": "raw.products contains the entire namespace product scope, including unrelated products. Use typed structured assertions and explicit identity checks; array position alone proves no identity.",
            "binding": "Installed target verification capability supplies these facts; structured assertions use the installed assertion capability. No separate per-product verifier capability is required when those typed operations suffice.",
        },
        "assertion_contract_examples": [
            {"type": "business_field", "parameters": {"object": "$object", "field": "revision"},
                "expected": 1, "evidence": ["business"]},
            {"type": "structured", "parameters": {"operation": "unchanged",
                "left": {"source": "initial_facts", "path": ["raw", "products"]},
                "right": {"source": "result_facts", "path": ["raw", "products"]}},
                "expected": True, "evidence": ["initial", "business"]},
        ],
        "example_policy": "Examples describe serialization only. Choose actual expected values, facts, labels and preservation requirements from the selected rule and scenario; examples are not business truth.",
        "limitations": [
            "这些是已安装协议描述，不是业务授权；按实际能力精确名称和版本声明，仍需审核、准备、准入与证据",
            "初态数组下标只是合法结构路径示例；必须核验所选对象实际身份和条件，不能默认第一个账号就是目标角色",
            "账号维护仅支持初态账号范围内的 active/role PATCH；没有 user.detail 动态路由模板，不得臆造",
            "并发与跨会话不是单个动作自动具备的性质，必须声明完整组/会话/交接并独立核验",
            "页面控件与页面断言必须引用仍有效的实际观察；API 合同不能替代 UI 证据",
            "认证凭据不能从角色名、账号引用或事实目录推导；没有冻结的实际输入时保留待办，不输出密码或臆造密钥引用",
        ],
    }

    async def facts(self, target, object_id, namespace):
        facts = await super().facts(target, object_id, namespace)
        async with httpx.AsyncClient(timeout=5, trust_env=False, follow_redirects=False) as client:
            response = await client.get(
                target["origin"] + "/control/accounts",
                headers={"X-Verification-Key": target["secrets"]["verification_key"]},
            )
        a.require(
            response.status_code == 200 and len(response.content) <= 100000,
            "ACCOUNT_READBACK_UNAVAILABLE",
        )
        data = response.json()
        a.require(
            data.get("build_id") == target["build_id"]
            and isinstance(data.get("accounts"), list)
            and all(set(row) == {"id", "username", "role", "active"} for row in data["accounts"]),
            "ACCOUNT_READBACK_INVALID",
        )
        facts["raw"]["accounts"] = data["accounts"]
        return facts

    def normalize_request(self, request, binding):
        path = request["path"]
        if request["method"] == "PATCH" and path in {
            "/api/users/" + row["id"] for row in binding["initial_facts"]["raw"].get("accounts", [])
        }:
            a.require(
                isinstance(request["body"], dict)
                and bool(request["body"])
                and set(request["body"]) <= {"active", "role"},
                "ACCOUNT_PATCH_SCHEMA_INVALID",
                422,
            )
            return {
                "action": "http_request",
                "method": "PATCH",
                "path": path,
                "body": request["body"],
            }
        return super().normalize_request(request, binding)

    def browser_policy(self, target, binding, case):
        policy = super().browser_policy(target, binding, case)
        return {**policy, "order_list_collection": True,
            "read_paths": [*policy["read_paths"], "/api/users", "/api/roles"]}

    def validate_seed(self, parameters, actions):
        data = Seed.model_validate(parameters)
        for name, minimum, maximum in (
            ("line_quantities", 1, 999),
            ("stock_per_product", 0, 1_000_000_000),
            ("prices", 0, 1_000_000_000),
        ):
            values = getattr(data, name)
            a.require(
                values is None or all(type(v) is int and minimum <= v <= maximum for v in values),
                "PREPARATION_VALUE_INVALID",
                422,
            )
        used = {
            "catalog": set(),
            "draft": {"create"},
            "confirmed": {"create", "confirm"},
            "shipped": {"create", "confirm", "ship"},
            "completed": {"create", "confirm", "ship", "complete"},
            "cancelled": {"create", "cancel"},
        }[data.initial_state]
        a.require(data.target_action not in used, "PREPARATION_WOULD_PERFORM_TARGET_ACTION")
        for action in actions:
            payload = action.approved_input
            name = payload.get("action")
            if name == "http_request":
                name = (
                    "create"
                    if payload.get("path") == "/api/orders" and payload.get("method") == "POST"
                    else (
                        payload.get("body", {}).get("action")
                        if isinstance(payload.get("body"), dict)
                        else None
                    )
                )
            a.require(name not in used, "PREPARATION_WOULD_PERFORM_TARGET_ACTION")
        return data.model_dump()


ADAPTER = OrderAdapterV3()
