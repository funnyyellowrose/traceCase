"""Bounded data comparisons over trusted evidence, with no expression evaluator."""
import json
from typing import Literal

from pydantic import Field, StrictInt, model_validator

from app.product_assets import Input, digest, require


class EvidenceValue(Input):
    source: Literal["initial_facts", "result_facts", "initial_identity", "result_identity", "action_response", "action_input", "page_collection"]
    action_id: str | None = None
    path: list[str | StrictInt] = Field(default_factory=list, max_length=12)

    @model_validator(mode="after")
    def valid(self):
        require((self.source in {"action_response", "action_input", "page_collection"}) == bool(self.action_id), "ASSERTION_ACTION_REFERENCE_REQUIRED", 422)
        require(all(type(p) is str and bool(p) or type(p) is int and p >= 0 for p in self.path), "ASSERTION_PATH_INVALID", 422)
        return self


class StructuredParameters(Input):
    operation: Literal["json_equal", "count", "unique", "unchanged", "delta", "contains", "inventory_balanced", "list_complete"]
    left: EvidenceValue
    right: EvidenceValue | None = None
    field: str | None = Field(default=None, min_length=1, max_length=100)
    where: dict = Field(default_factory=dict, max_length=20)

    @model_validator(mode="after")
    def valid(self):
        require(self.operation not in {"unchanged", "delta"} or self.right is not None, "ASSERTION_RIGHT_REFERENCE_REQUIRED", 422)
        require(self.operation != "unique" or self.field is not None, "ASSERTION_UNIQUE_FIELD_REQUIRED", 422)
        require(not self.where or self.operation in {"count", "unique", "contains"}, "ASSERTION_FILTER_NOT_SUPPORTED", 422)
        return self


def select_path(value, path):
    for part in path:
        require(isinstance(value, dict) and type(part) is str and part in value
            or isinstance(value, list) and type(part) is int and 0 <= part < len(value), "ASSERTION_PATH_UNAVAILABLE")
        value = value[part]
    return value


def read(ref, evidence):
    values = []
    for event in evidence:
        content = event.content
        if event.source not in {"business", "browser"} or event.phase == "supplement":
            continue
        if (ref.source in {"initial_identity", "result_identity"} and event.source == "browser"
                and event.phase == ("initial" if ref.source == "initial_identity" else "result")
                and "identity" in content and (ref.source != "initial_identity" or content.get("verified") is True)):
            value = content["identity"]
        elif ref.source == "initial_facts" and event.phase == "initial" and content.get("verified") is True and "initial_facts" in content:
            value = content["initial_facts"]
        elif ref.source == "result_facts" and event.source == "business" and event.phase == "result" and "facts" in content:
            value = content["facts"]
        elif ref.source == "page_collection" and event.source == "browser" and event.phase == "result" and ref.action_id in content.get("collections", {}):
            value = content["collections"][ref.action_id]
        elif (ref.source in {"action_response", "action_input"} and event.source == "browser" and event.phase == "action"
                and content.get("action_id") == ref.action_id and content.get("outcome") == "observed" and content.get("reached_website") is True):
            if ref.source == "action_response":
                require(content.get("response_body_complete") is True and isinstance(content.get("response_body"), str), "ASSERTION_RESPONSE_INCOMPLETE")
                require(len(content["response_body"].encode()) <= 1_000_000, "ASSERTION_INPUT_TOO_LARGE")
                value = json.loads(content["response_body"])
            else:
                require("resolved_input" in content, "ASSERTION_INPUT_UNAVAILABLE")
                value = content["resolved_input"]
        else:
            continue
        selected = select_path(value, ref.path)
        require(len(json.dumps(selected, ensure_ascii=False, allow_nan=False).encode()) <= 1_000_000, "ASSERTION_INPUT_TOO_LARGE")
        values.append((selected, event))
    require(bool(values), "ASSERTION_SOURCE_MISSING")
    require(len({digest(v) for v, _ in values}) == 1, "ASSERTION_SOURCE_CONFLICT")
    return values[0][0], [e for _, e in values]


def compare(parameters, left, right, expected):
    operation = parameters.operation
    if parameters.where:
        require(isinstance(left, list) and len(left) <= 10000, "ASSERTION_COLLECTION_UNAVAILABLE")
        left = [row for row in left if isinstance(row, dict) and all(key in row and digest(row[key]) == digest(value)
            for key, value in parameters.where.items())]
    if operation == "json_equal":
        return digest(left) == digest(right if parameters.right else expected)
    if operation == "unchanged":
        return digest(left) == digest(right)
    if operation == "delta":
        require(type(left) in {int, float} and type(right) in {int, float} and type(expected) in {int, float}, "ASSERTION_NUMERIC_VALUES_REQUIRED")
        return right - left == expected
    if operation in {"count", "unique", "contains"}:
        require(isinstance(left, list) and len(left) <= 10000, "ASSERTION_COLLECTION_UNAVAILABLE")
        if operation == "count":
            return type(expected) is int and len(left) == expected
        if operation == "contains":
            return any(digest(row) == digest(expected) for row in left)
        require(all(isinstance(row, dict) and parameters.field in row for row in left), "ASSERTION_FIELD_UNAVAILABLE")
        return (len({digest(row[parameters.field]) for row in left}) == len(left)) is expected
    if operation == "inventory_balanced":
        require(isinstance(left, dict) and isinstance(left.get("orders"), list) and isinstance(left.get("products"), list), "ASSERTION_INVENTORY_UNAVAILABLE")
        reserved = {}
        for order in left["orders"]:
            if order["state"] == "confirmed":
                for line in order["lines"]:
                    reserved[line["product_id"]] = reserved.get(line["product_id"], 0) + line["quantity"]
        products = left["products"]
        actual = (len({p["id"] for p in products}) == len(products) and set(reserved) <= {p["id"] for p in products}
            and all(type(p["reserved"]) is int and type(p["on_hand"]) is int
                and 0 <= p["reserved"] <= p["on_hand"] and p["reserved"] == reserved.get(p["id"], 0) for p in products))
        return actual is expected
    if operation == "list_complete":
        require(isinstance(left, dict) and isinstance(left.get("pages"), list) and bool(left["pages"]), "ASSERTION_PAGINATION_UNAVAILABLE")
        require(left.get("page_identity_valid", True) is True, "ASSERTION_PAGE_IDENTITY_CONFLICT")
        pages = left["pages"]
        total, size, query = pages[0]["total"], pages[0]["size"], pages[0]["query"]
        require(type(total) is int and total >= 0 and type(size) is int and size > 0 and len(pages) <= 1000, "ASSERTION_PAGINATION_INVALID")
        complete = len(pages) == max(1, (total + size - 1) // size)
        complete = complete and all(p["page"] == index + 1 and p["size"] == size and p["total"] == total
            and digest(p["query"]) == digest(query) and len(p["items"]) == min(size, max(0, total - index * size)) for index, p in enumerate(pages))
        items = [item for page in pages for item in page["items"]]
        complete = complete and len(items) == total and len({item["id"] for item in items}) == total
        if parameters.right:
            require(isinstance(right, list), "ASSERTION_COLLECTION_UNAVAILABLE")
            complete = complete and sorted(digest(item) for item in items) == sorted(digest(item) for item in right)
        return complete is expected
    raise ValueError("ASSERTION_OPERATION_UNAVAILABLE")


def evaluate(assertion, evidence):
    events = []
    try:
        left, events = read(assertion.parameters.left, evidence)
        right = None
        if assertion.parameters.right:
            right, others = read(assertion.parameters.right, evidence)
            events.extend(others)
        require(set(assertion.evidence) <= {label for event in events for label in event.labels}, "ASSERTION_EVIDENCE_LABEL_MISSING")
        passed = compare(assertion.parameters, left, right, assertion.expected)
        return {"id": assertion.id, "status": "passed" if passed else "failed", "evidence_ids": list(dict.fromkeys(e.id for e in events)),
            "actual_sha256": digest({"left": left, "right": right}), "operation": assertion.parameters.operation}
    except (ValueError, KeyError, TypeError, OverflowError) as exc:
        return {"id": assertion.id, "status": "unknown", "reason": str(exc)[:200], "evidence_ids": [e.id for e in events]}
