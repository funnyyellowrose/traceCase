"""Versioned coverage claims and bounded runtime values; no executable expressions."""
from typing import Literal
import uuid
import re

from pydantic import Field, StrictInt, model_validator

from app.product_assets import Input, require

Channel = Literal["ui", "api", "mixed"]


class CoverageClaim(Input):
    rule_version_id: str
    obligation_id: str = Field(min_length=1, max_length=100)
    precondition_indices: list[StrictInt] = Field(min_length=1, max_length=100)
    step_indices: list[StrictInt] = Field(min_length=1, max_length=100)
    expected_indices: list[StrictInt] = Field(min_length=1, max_length=100)
    action_ids: list[str] = Field(max_length=100)
    assertion_ids: list[str] = Field(min_length=1, max_length=100)
    evidence: list[str] = Field(min_length=1, max_length=100)


class RuntimeBinding(Input):
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,59}$")
    type: Literal["string", "integer", "number", "boolean", "object_id"]
    source: Literal["initial", "action_response", "action_input", "request_key", "ui_request_key"]
    action_id: str | None = Field(default=None, description="Required only for action_response/action_input; must be null for initial/request_key/ui_request_key.")
    path: list[str | StrictInt] = Field(default_factory=list, max_length=12,
        description="Data path for initial/action_response/action_input. Must be [] for request_key/ui_request_key; the generated key is bound directly, not read from body.request_key.")
    minimum: float | None = None
    maximum: float | None = None
    choices: list[str] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def valid(self):
        require((self.source in {"action_response", "action_input"}) == bool(self.action_id), "BINDING_ACTION_SOURCE_INVALID", 422)
        require(self.source not in {"request_key", "ui_request_key"} or not self.path and self.type == "string", "REQUEST_KEY_BINDING_INVALID", 422)
        require(all(type(p) is str and bool(p) or type(p) is int and p >= 0 for p in self.path), "BINDING_PATH_INVALID", 422)
        require(self.minimum is None or self.maximum is None or self.minimum <= self.maximum, "BINDING_RANGE_INVALID", 422)
        return self


def references(value):
    if isinstance(value, dict):
        if "$route" in value:
            spec = value["$route"]
            require(set(value) == {"$route"} and isinstance(spec, dict) and set(spec) == {"name", "id"}
                and isinstance(spec["name"], str) and spec["name"] in ROUTES, "ROUTE_TEMPLATE_NOT_REGISTERED", 422)
        if "$binding" in value:
            require(set(value) == {"$binding"} and isinstance(value["$binding"], str), "BINDING_REFERENCE_INVALID", 422)
            return {value["$binding"]}
        return set().union(*(references(v) for v in value.values())) if value else set()
    if isinstance(value, list):
        return set().union(*(references(v) for v in value)) if value else set()
    return set()


ROUTES = {"order.detail": "/api/orders/{id}", "order.actions": "/api/orders/{id}/actions",
    "product.detail": "/api/products/{id}", "customer.detail": "/api/customers/{id}"}


def route(value):
    require(isinstance(value, dict) and set(value) == {"name", "id"} and value["name"] in ROUTES,
        "ROUTE_TEMPLATE_NOT_REGISTERED", 422)
    require(isinstance(value["id"], str) and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value["id"]) is not None,
        "ROUTE_OBJECT_ID_INVALID", 422)
    return ROUTES[value["name"]].format(id=value["id"])


def resolve(value, bindings, initial, responses, inputs, generated):
    """Resolve only exact markers against trusted, task-local values."""
    if isinstance(value, dict) and "$binding" in value:
        references(value)
        spec = bindings.get(value["$binding"])
        require(spec is not None, "BINDING_NOT_DECLARED")
        if spec.source == "ui_request_key":
            require(spec.name in generated, "BINDING_SOURCE_NOT_YET_OBSERVED")
            result = generated[spec.name]
        elif spec.source == "request_key":
            result = generated.setdefault(spec.name, uuid.uuid4().hex)
        else:
            result = initial if spec.source == "initial" else (responses if spec.source == "action_response" else inputs).get(spec.action_id)
            require(result is not None, "BINDING_SOURCE_NOT_YET_OBSERVED")
            for part in spec.path:
                require(isinstance(result, dict) and type(part) is str and part in result
                    or isinstance(result, list) and type(part) is int and 0 <= part < len(result), "BINDING_PATH_UNAVAILABLE")
                result = result[part]
        types = {"string": lambda x: isinstance(x, str), "object_id": lambda x: isinstance(x, str) and bool(x),
            "integer": lambda x: type(x) is int, "number": lambda x: type(x) in {int, float}, "boolean": lambda x: type(x) is bool}
        require(types[spec.type](result), "BINDING_VALUE_TYPE_MISMATCH")
        require(spec.minimum is None or type(result) in {int, float} and result >= spec.minimum, "BINDING_VALUE_OUTSIDE_CONSTRAINT")
        require(spec.maximum is None or type(result) in {int, float} and result <= spec.maximum, "BINDING_VALUE_OUTSIDE_CONSTRAINT")
        require(not spec.choices or result in spec.choices, "BINDING_VALUE_OUTSIDE_CONSTRAINT")
        return result
    if isinstance(value, dict) and "$route" in value:
        require(set(value) == {"$route"}, "ROUTE_TEMPLATE_NOT_REGISTERED", 422)
        return route(resolve(value["$route"], bindings, initial, responses, inputs, generated))
    if isinstance(value, dict):
        return {k: resolve(v, bindings, initial, responses, inputs, generated) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve(v, bindings, initial, responses, inputs, generated) for v in value]
    return value


class BoundActions:
    def __init__(self, case, initial):
        self.case, self.initial = case, initial
        self.specs = {b.name: b for b in case.bindings}
        self.responses, self.inputs, self.generated, self.cache = {}, {}, {}, {}

    def ready(self):
        result = []
        for action in self.case.actions:
            if action.id not in self.cache:
                try:
                    self.cache[action.id] = action.approved_input if self.case.schema_version == "functional-case-v1" else resolve(
                        action.approved_input, self.specs, self.initial, self.responses, self.inputs, self.generated)
                except ValueError as exc:
                    if str(exc) == "BINDING_SOURCE_NOT_YET_OBSERVED":
                        continue
                    raise
            result.append(action.model_copy(update={"approved_input": self.cache[action.id]}))
        return result

    def observed(self, action_id, response):
        require(action_id in self.cache, "RESOLVED_ACTION_NOT_FOUND")
        self.inputs[action_id] = self.cache[action_id]
        if response is not None:
            self.responses[action_id] = response

    def match(self, actual, channel, observed):
        from app.product_assets import digest
        for action in self.case.actions:
            if action.id in observed or self.case.schema_version != "functional-case-v1" and action.channel != channel:
                continue
            trial = dict(self.generated)
            for name in references(action.approved_input):
                spec = self.specs.get(name)
                if spec and spec.source == "ui_request_key" and name not in trial:
                    key = (actual.get("body") or {}).get("request_key")
                    if isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9_-]{8,100}", key):
                        trial[name] = key
            try:
                expected = self.cache.get(action.id)
                if expected is None:
                    expected = action.approved_input if self.case.schema_version == "functional-case-v1" else resolve(
                        action.approved_input, self.specs, self.initial, self.responses, self.inputs, trial)
            except ValueError as exc:
                if str(exc) == "BINDING_SOURCE_NOT_YET_OBSERVED":
                    continue
                raise
            if digest(expected) == digest(actual):
                self.generated.update(trial)
                self.cache[action.id] = expected
                return action.model_copy(update={"approved_input": expected})
        return None
