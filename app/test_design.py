"""C05 reviewed functional semantics and typed, acyclic flow declarations."""
from graphlib import CycleError, TopologicalSorter
from typing import Annotated, Any, Literal

from pydantic import Field, model_validator, model_serializer

from app.agent_contracts import ActionRequirement, AuthenticationPolicy
from app.product_assets import Input, require
from app.case_semantics import Channel, CoverageClaim, RuntimeBinding, references
from app.structured_assertions import StructuredParameters
from app.page_collections import OrderListCollection

FUNCTIONAL_SCHEMAS = {"functional-case-v1", "functional-case-v2"}

ValueType = Literal["string", "integer", "number", "boolean", "object_id"]


class DataValue(Input):
    type: ValueType
    value: Any = None
    variable: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,59}$")
    minimum: float | None = None
    maximum: float | None = None
    choices: list[str] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def valid(self):
        require((self.value is None) != (self.variable is None), "DATA_FIXED_OR_VARIABLE_REQUIRED", 422)
        if self.value is not None:
            valid = {"string": lambda x: isinstance(x, str), "object_id": lambda x: isinstance(x, str) and bool(x),
                "integer": lambda x: type(x) is int, "number": lambda x: type(x) in {int, float}, "boolean": lambda x: type(x) is bool}
            require(valid[self.type](self.value), "DATA_TYPE_MISMATCH", 422)
            if self.minimum is not None or self.maximum is not None:
                require(type(self.value) in {int, float} and (self.minimum is None or self.value >= self.minimum)
                    and (self.maximum is None or self.value <= self.maximum), "DATA_VALUE_OUTSIDE_CONSTRAINT", 422)
            if self.choices:
                require(self.value in self.choices, "DATA_VALUE_OUTSIDE_CONSTRAINT", 422)
        require(self.minimum is None or self.maximum is None or self.minimum <= self.maximum, "DATA_RANGE_INVALID", 422)
        return self


class CapabilityNeed(Input):
    kind: Literal["preparation", "verification", "assertion", "evidence", "execution"]
    name: str = Field(min_length=1, max_length=100)
    version: str = Field(min_length=1, max_length=100)


class SelectorParameters(Input):
    selector: str = Field(min_length=1, max_length=1000)


class BusinessParameters(Input):
    object: str = Field(min_length=1, max_length=1000)
    field: str = Field(min_length=1, max_length=1000)


class EmptyParameters(Input):
    pass


class AssertionBase(Input):
    id: str = Field(min_length=1, max_length=100)
    evidence: list[str] = Field(min_length=1, max_length=20)


class PageTextAssertion(AssertionBase):
    type: Literal["page_text"]
    parameters: SelectorParameters
    expected: str = Field(min_length=1)


class ElementAssertion(AssertionBase):
    type: Literal["element_exists"]
    parameters: SelectorParameters
    expected: bool = Field(strict=True)


class UrlAssertion(AssertionBase):
    type: Literal["url"]
    parameters: EmptyParameters
    expected: str = Field(min_length=1)


class BusinessAssertion(AssertionBase):
    type: Literal["business_field"]
    parameters: BusinessParameters
    expected: str | int | float | bool


class StructuredAssertion(AssertionBase):
    type: Literal["structured"]
    parameters: StructuredParameters
    expected: Any


Assertion = Annotated[PageTextAssertion | ElementAssertion | UrlAssertion | BusinessAssertion | StructuredAssertion, Field(discriminator="type")]


class Handoff(Input):
    producer: str
    field: str
    type: ValueType
    producer_role: str


class FlowNode(Input):
    key: str = Field(min_length=1, max_length=100)
    role: str = Field(min_length=1, max_length=60)
    account_ref: str | None = Field(default=None, min_length=1, max_length=100)
    created_order_action_id: str | None = Field(default=None, min_length=1, max_length=100)


    @model_serializer(mode="wrap")
    def serialize(self, handler):
        result = handler(self)
        if self.account_ref is None:
            result.pop("account_ref", None)
        if self.created_order_action_id is None:
            result.pop("created_order_action_id", None)
        return result
    after: list[str] = Field(default_factory=list)
    produces: dict[str, ValueType] = Field(default_factory=dict)
    consumes: list[Handoff] = Field(default_factory=list)
    resources: list[str] = Field(default_factory=list)
    case_version_id: str | None = None


class Retention(Input):
    producer: str
    field: str
    consumers: list[str] = Field(min_length=1)
    evidence_before_handoff: Literal[True]
    keep_on_failure: bool


class Competition(Input):
    key: str
    participants: list[str] = Field(min_length=2)
    concurrency_goal: int = Field(ge=2)
    evidence: list[str] = Field(min_length=1)
    request_action_ids: dict[str, str] = Field(default_factory=dict, max_length=2)

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        result = handler(self)
        if not self.request_action_ids:
            result.pop("request_action_ids", None)
        return result


class Flow(Input):
    nodes: list[FlowNode] = Field(min_length=1, max_length=100)
    retention: list[Retention] = Field(default_factory=list)
    competition_groups: list[Competition] = Field(default_factory=list)

    @model_validator(mode="after")
    def valid(self):
        nodes = {n.key: n for n in self.nodes}
        require(len(nodes) == len(self.nodes) and all(set(n.after) <= nodes.keys() for n in self.nodes), "FLOW_NODE_REFERENCE_INVALID", 422)
        try:
            tuple(TopologicalSorter({n.key: set(n.after) for n in self.nodes}).static_order())
        except CycleError:
            require(False, "FLOW_CYCLE", 422)
        for node in self.nodes:
            require(node.created_order_action_id is None or len(node.produces) == 1
                and list(node.produces.values()) == ["object_id"], "FLOW_CREATED_ORDER_OUTPUT_INVALID", 422)
            ancestors, pending = set(), list(node.after)
            while pending:
                key = pending.pop()
                if key not in ancestors:
                    ancestors.add(key)
                    pending.extend(nodes[key].after)
            for binding in node.consumes:
                require(binding.producer in ancestors and nodes[binding.producer].role == binding.producer_role
                    and nodes[binding.producer].produces.get(binding.field) == binding.type, "FLOW_HANDOFF_TYPE_OR_ROLE_INVALID", 422)
                matches = [r for r in self.retention if r.producer == binding.producer and r.field == binding.field and node.key in r.consumers]
                require(len(matches) == 1, "FLOW_OBJECT_RETENTION_REQUIRED", 422)
        for rule in self.retention:
            require(rule.producer in nodes and rule.field in nodes[rule.producer].produces and len(rule.consumers) == len(set(rule.consumers))
                and set(rule.consumers) <= nodes.keys() and all(any(b.producer == rule.producer and b.field == rule.field for b in nodes[c].consumes)
                    for c in rule.consumers), "FLOW_RETENTION_REFERENCE_INVALID", 422)
        for group in self.competition_groups:
            require(len(group.participants) == len(set(group.participants)) and set(group.participants) <= nodes.keys()
                and group.concurrency_goal <= len(group.participants), "FLOW_COMPETITION_INVALID", 422)
            require(not group.request_action_ids or len(group.participants) == 2 and group.concurrency_goal == 2
                and set(group.request_action_ids) == set(group.participants), "COMPETITION_REQUEST_MAPPING_INVALID", 422)
        return self


class PreparationSpec(Input):
    name: str = Field(min_length=1, max_length=100)
    version: str = Field(min_length=1, max_length=100)
    parameters: dict


class RuntimeChecks(Input):
    initial_fields: dict[str, str | int | float | bool] = Field(min_length=1, max_length=30)
    unchanged_fields: list[str] = Field(min_length=1, max_length=30)


class FunctionalCase(Input):
    schema_version: Literal["functional-case-v1", "functional-case-v2"] = "functional-case-v1"
    scenario: Literal["positive", "negative", "boundary", "permission", "observation"]
    target_role: str = Field(min_length=1, max_length=60)
    rule_version_ids: list[str] = Field(min_length=1, max_length=200)
    preconditions: list[str] = Field(min_length=1, max_length=100)
    data: dict[str, DataValue]
    steps: list[str] = Field(min_length=1, max_length=100)
    expected: list[str] = Field(min_length=1, max_length=100)
    authentication: AuthenticationPolicy
    actions: list[ActionRequirement] = Field(max_length=100)
    assertions: list[Assertion] = Field(min_length=1, max_length=100)
    forbidden_effects: list[str] = Field(min_length=1, max_length=100)
    initial_evidence: list[str] = Field(min_length=1, max_length=30)
    result_evidence: list[str] = Field(min_length=1, max_length=30)
    capabilities: list[CapabilityNeed] = Field(min_length=1, max_length=30)
    preparation_mode: Literal["template", "manual_binding"]
    flow: Flow | None = None
    requires_semantic_review: bool = False
    clarification_ids: list[str] = Field(default_factory=list)
    preparation: PreparationSpec | None = None
    runtime_checks: RuntimeChecks | None = None
    channel: Channel | None = None
    coverage_claims: list[CoverageClaim] = Field(default_factory=list, max_length=200)
    bindings: list[RuntimeBinding] = Field(default_factory=list, max_length=100)
    page_collections: list[OrderListCollection] = Field(default_factory=list, max_length=5)
    account_ref: str | None = Field(default=None, min_length=1, max_length=100)

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        result = handler(self)
        if not self.page_collections:
            result.pop("page_collections", None)
        if self.schema_version == "functional-case-v1":
            for key in ("channel", "coverage_claims", "bindings", "account_ref"):
                result.pop(key, None)
        return result

    @model_validator(mode="after")
    def valid(self):
        require(len(self.rule_version_ids) == len(set(self.rule_version_ids)), "CASE_DUPLICATE_RULE", 422)
        require(len({a.id for a in self.assertions}) == len(self.assertions) and len({a.id for a in self.actions}) == len(self.actions), "CASE_DUPLICATE_ACTION_OR_ASSERTION", 422)
        require(self.scenario == "observation" or bool(self.actions), "CASE_REQUIRED_ACTION_MISSING", 422)
        needed = {"verification", "assertion", "evidence", "execution"}
        if self.preparation_mode == "template":
            needed.add("preparation")
        require(needed <= {c.kind for c in self.capabilities}, "CASE_CAPABILITY_DECLARATIONS_INCOMPLETE", 422)
        require(all(s.strip() for s in self.steps + self.expected + self.preconditions + self.forbidden_effects), "CASE_EMPTY_SEMANTIC_FIELD", 422)
        if self.schema_version == "functional-case-v1":
            require(self.channel is None and not self.coverage_claims and not self.bindings and not self.page_collections and self.account_ref is None
                and all(a.channel is None for a in self.actions) and all(a.type != "structured" for a in self.assertions), "V2_FIELDS_REQUIRE_NEW_CASE_VERSION", 422)
            return self
        require(self.channel is not None and all(a.channel is not None
            and (self.channel == "mixed" or a.channel == self.channel) for a in self.actions), "CASE_CHANNEL_REQUIRED_OR_MISMATCH", 422)
        require(len({item.id for item in self.page_collections}) == len(self.page_collections), "DUPLICATE_PAGE_COLLECTION", 422)
        collection_ids = {item.id for item in self.page_collections}
        for assertion in self.assertions:
            if assertion.type == "structured":
                for ref in (assertion.parameters.left, assertion.parameters.right):
                    require(ref is None or ref.source != "page_collection" or ref.action_id in collection_ids,
                        "PAGE_COLLECTION_NOT_DECLARED", 422)
        require(len({b.name for b in self.bindings}) == len(self.bindings), "DUPLICATE_RUNTIME_BINDING", 422)
        bindings = {b.name: b for b in self.bindings}
        prior = set()
        for action in self.actions:
            used = references(action.approved_input)
            require(used <= bindings.keys(), "BINDING_NOT_DECLARED", 422)
            request_keys = {name for name in used if bindings[name].source in {"request_key", "ui_request_key"}}
            if request_keys:
                body = action.approved_input.get("body")
                require(all(action.channel == ("ui" if bindings[name].source == "ui_request_key" else "api") for name in request_keys)
                    and action.approved_input.get("action") == "http_request"
                    and isinstance(body, dict) and len(request_keys) == 1
                    and body.get("request_key") == {"$binding": next(iter(request_keys))}
                    and not references({k: v for k, v in action.approved_input.items() if k != "body"}) & request_keys
                    and not references({k: v for k, v in body.items() if k != "request_key"}) & request_keys,
                    "REQUEST_KEY_REQUIRES_API_TRANSPORT_FIELD", 422)
            require(all(bindings[name].action_id is None or bindings[name].action_id in prior for name in used), "BINDING_FORWARD_OR_SELF_REFERENCE", 422)
            prior.add(action.id)
        require(all(b.action_id is None or b.action_id in prior for b in self.bindings), "BINDING_ACTION_NOT_FOUND", 422)
        for assertion in self.assertions:
            if assertion.type == "structured":
                require(all(ref.action_id is None or ref.action_id in
                    (collection_ids if ref.source == "page_collection" else prior) for ref in
                    [assertion.parameters.left, *([assertion.parameters.right] if assertion.parameters.right else [])]),
                    "ASSERTION_ACTION_REFERENCE_INVALID", 422)
        keys = [(c.rule_version_id, c.obligation_id) for c in self.coverage_claims]
        require(len(keys) == len(set(keys)), "DUPLICATE_COVERAGE_CLAIM", 422)
        for claim in self.coverage_claims:
            require(claim.rule_version_id in self.rule_version_ids, "COVERAGE_RULE_NOT_IN_CASE", 422)
            require(all(0 <= i < len(self.preconditions) for i in claim.precondition_indices)
                and all(0 <= i < len(self.steps) for i in claim.step_indices)
                and all(0 <= i < len(self.expected) for i in claim.expected_indices), "COVERAGE_INDEX_INVALID", 422)
            require(set(claim.action_ids) <= prior and (bool(claim.action_ids) or self.scenario == "observation")
                and set(claim.assertion_ids) <= {a.id for a in self.assertions}, "COVERAGE_PROOF_REFERENCE_INVALID", 422)
            labels = {e for a in self.assertions if a.id in claim.assertion_ids for e in a.evidence}
            require(set(claim.evidence) <= labels, "COVERAGE_EVIDENCE_NOT_IN_ASSERTION", 422)
        return self


def coverage(cases):
    result = {}
    for vid, plan in cases:
        for rule in plan.rule_version_ids:
            bucket = result.setdefault(rule, {})
            bucket.setdefault(plan.scenario, []).append(vid)
    return result


def case_plan(content):
    from app.product_assets import DeliveryError
    try:
        return FunctionalCase.model_validate({k: v for k, v in content.items()
            if k not in {"provenance", "previous_human_version_id"}})
    except ValueError:
        raise DeliveryError("CASE_SCHEMA_INVALID", 422) from None
