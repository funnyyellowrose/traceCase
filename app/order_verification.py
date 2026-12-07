"""Code-installed, GET-only order facts reader; no evaluator or preparation access."""
from dataclasses import dataclass
from datetime import datetime
import re
from urllib.parse import urlsplit

import httpx

from app import product_assets as a
from app.delivery_verification import capture
from app.execution_admission import Capability


@dataclass(frozen=True)
class OrderReader:
    base_url: str
    namespace: str
    credential_reference: str
    expected_build: str
    expected_generation: int

    def configuration(self):
        # Store a credential reference, never the secret in a frozen manifest.
        return {"base_url": self.base_url, "namespace": self.namespace,
            "credential_reference": self.credential_reference, "expected_build": self.expected_build,
            "expected_generation": self.expected_generation, "schema": "order-schema-v1"}

    def capability(self):
        return Capability("verification", "order.readonly", "1", read_order,
            self.configuration(), {"type": "object", "required": ["object_id"]},
            {"type": "object", "required": ["build_id", "orders", "captured_at"]})


async def read_order(reader, object_id, verification_key, *, transport=None):
    facts = await read_scope(reader, verification_key, object_id=object_id, transport=transport)
    a.require(len(facts.get("orders", [])) == 1 and facts["orders"][0].get("id") == object_id,
        "ORDER_READBACK_OBJECT_MISMATCH")
    return facts


async def read_scope(reader, verification_key, *, object_id=None, transport=None):
    """GET a fixed application-configured endpoint; never follows redirects.

    Secrets are resolved by a trusted coordinator and passed only for this call.
    URLs, namespace and object IDs cannot be supplied by a model tool payload.
    """
    url = urlsplit(reader.base_url)
    a.require(url.scheme in {"http", "https"} and url.hostname and not url.username
        and not url.password and url.path in {"", "/"} and not url.query and not url.fragment,
        "ORDER_VERIFIER_ORIGIN_INVALID", 422)
    a.require(re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", reader.namespace) is not None
        and (object_id is None or isinstance(object_id, str) and 0 < len(object_id) <= 100), "ORDER_VERIFIER_SCOPE_INVALID", 422)
    async with httpx.AsyncClient(transport=transport, timeout=5, follow_redirects=False, trust_env=False) as client:
        response = await client.get(reader.base_url.rstrip("/") + "/control/verify",
            params={"namespace": reader.namespace, **({"oid": object_id} if object_id is not None else {})},
            headers={"X-Verification-Key": verification_key})
        a.require(response.status_code == 200, "ORDER_READBACK_UNAVAILABLE")
        a.require(len(response.content) <= 2_000_000, "ORDER_READBACK_TOO_LARGE")
        facts = response.json()
    a.require(facts.get("build_id") == reader.expected_build and facts.get("schema_version") == "order-schema-v1"
        and facts.get("data_generation") == reader.expected_generation, "ORDER_READBACK_VERSION_DRIFT")
    a.require(facts.get("namespace") == reader.namespace and isinstance(facts.get("orders"), list)
        and len(facts["orders"]) <= 300 and all(row.get("namespace") == reader.namespace for row in facts["orders"])
        and all(row.get("namespace") == reader.namespace for row in facts.get("products", []))
        and all(row.get("namespace") == reader.namespace for row in facts.get("customers", [])), "ORDER_READBACK_OBJECT_MISMATCH")
    timestamp = datetime.fromisoformat(facts["captured_at"])
    a.require(timestamp.tzinfo is not None, "ORDER_READBACK_TIME_INVALID")
    return facts


def business_capture(scope, case, facts, *, sequence, labels):
    """Map only explicit allowlisted order fields to frozen business assertions."""
    a.require(facts["build_id"] == scope.build_id and facts["data_generation"] == scope.data_generation
        and len(facts["orders"]) == 1 and facts["orders"][0]["id"] == scope.object_id,
        "ORDER_READBACK_SCOPE_MISMATCH")
    values = {}
    order = facts["orders"][0]
    for assertion in case.assertions:
        if assertion.type != "business_field":
            continue
        a.require(assertion.parameters.object == scope.object_id, "ASSERTION_OBJECT_MISMATCH")
        field = assertion.parameters.field
        a.require(field in {"state", "total", "revision", "customer_id"}, "ORDER_FIELD_NOT_SUPPORTED")
        values[assertion.id] = {"parameters_sha256": a.digest(assertion.parameters.model_dump()),
            "available": field in order, "actual": order.get(field)}
    return capture(scope, case, source="business", phase="result", sequence=sequence,
        labels=labels, content={"assertions": values, "facts": facts,
            "fact_captured_at": facts["captured_at"]})
