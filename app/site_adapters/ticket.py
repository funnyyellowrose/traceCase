"""Ticket-specific preparation, readback and browser policies; no core changes."""
import httpx
from typing import Literal

from app import product_assets as a


class Seed(a.Input):
    initial_state: Literal["assigned"]
    target_action: Literal["resolve"]


class TicketAdapter:
    name, version = "ticket.v1", "1"
    seed_schema = Seed
    fact_fields = {"state", "revision", "assignee", "priority", "title"}

    def validate_seed(self, parameters, actions):
        a.require(all(r.approved_input.get("action") not in {"create", "assign"} for r in actions), "PREPARATION_WOULD_PERFORM_TARGET_ACTION")
        return Seed.model_validate(parameters).model_dump()

    async def build(self, target):
        async with httpx.AsyncClient(timeout=5, trust_env=False, follow_redirects=False) as client:
            response = await client.get(target["origin"] + "/api/build")
            a.require(response.status_code == 200, "TARGET_BUILD_UNAVAILABLE")
            return response.json()

    async def prepare(self, target, namespace, request_key, parameters):
        async with httpx.AsyncClient(timeout=10, trust_env=False, follow_redirects=False) as client:
            response = await client.post(target["origin"] + "/control/prepare", json={**parameters, "namespace": namespace, "request_key": request_key},
                headers={"X-Preparation-Key": target["secrets"]["preparation_key"]})
            a.require(response.status_code == 200, "TARGET_PREPARATION_RESPONSE_UNAVAILABLE")
            value = response.json()
        a.require(value.get("build_id") == target["build_id"] and value.get("data_generation") == target["data_generation"]
            and value.get("namespace") == namespace, "PREPARATION_RESPONSE_DRIFT")
        return value["ticket"]["id"]

    async def facts(self, target, object_id, namespace):
        async with httpx.AsyncClient(timeout=10, trust_env=False, follow_redirects=False) as client:
            response = await client.get(target["origin"] + "/control/verify", params={"namespace": namespace, "object_id": object_id},
                headers={"X-Verification-Key": target["secrets"]["verification_key"]})
            a.require(response.status_code == 200, "BUSINESS_READBACK_UNAVAILABLE")
            value = response.json()
        a.require(value.get("build_id") == target["build_id"] and value.get("data_generation") == target["data_generation"]
            and value.get("namespace") == namespace and len(value.get("tickets", [])) == 1
            and value["tickets"][0]["id"] == object_id, "BUSINESS_READBACK_SCOPE_MISMATCH")
        return {"build_id": value["build_id"], "data_generation": value["data_generation"], "namespace": namespace,
            "captured_at": value["captured_at"], "object": value["tickets"][0], "raw": value}

    def browser_policy(self, target, binding, case):
        return {"identity_path": "/api/me", "login_path": "/api/login", "logout_path": "/api/logout",
            "identity_selector": "[data-testid=identity]", "namespace_selector": "#namespace", "refresh_selector": "#refresh",
            "username_selector": "input[name=username]", "password_selector": "input[name=password]", "login_selector": "#login button[type=submit]",
            "read_paths": ["/api/me", "/api/tickets", "/api/tickets/" + binding["object_id"]], "scoped_lists": {"/api/tickets": {"items": []}}}

    def normalize_request(self, request, binding):
        a.require(request["path"] == f"/api/tickets/{binding['object_id']}/actions" and request["method"] == "POST", "BUSINESS_WRITE_ENDPOINT_NOT_APPROVED")
        body = request["body"]
        a.require(isinstance(body, dict) and set(body) == {"action", "revision", "request_key"}
            and body["action"] == "resolve" and type(body["revision"]) is int and body["revision"] > 0
            and isinstance(body["request_key"], str) and 8 <= len(body["request_key"]) <= 100, "BUSINESS_WRITE_SCHEMA_NOT_APPROVED")
        return {"action": "resolve"}

    def attempts(self, binding, case):
        return {}


ADAPTER = TicketAdapter()
