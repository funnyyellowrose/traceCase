"""B03: role-specific contracts and a registry of implemented, bounded tools."""
from __future__ import annotations

from datetime import UTC, datetime
import inspect
from typing import Literal

from pydantic import Field, model_validator, model_serializer

from app.product_assets import Input, digest, require
from app.workflow_context import RangeRead, Search, ChunkRead, read_range, search, read_chunks

Role = Literal["requirements", "design", "operation", "verification"]
Mode = Literal["analyze", "design", "survey", "execute", "observe", "verify"]
MODES = {"requirements": {"analyze"}, "design": {"design"},
         "operation": {"survey", "execute", "observe"}, "verification": {"verify"}}


class FrozenVersion(Input):
    asset_id: str
    version_id: str
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class Limits(Input):
    max_calls: int = Field(default=10, gt=0, le=1000)
    max_tokens: int = Field(default=16000, gt=0, le=10000000)
    max_steps: int = Field(default=30, gt=0, le=10000)
    deadline: datetime

    @model_validator(mode="after")
    def timezone_required(self):
        require(self.deadline.tzinfo is not None, "DEADLINE_TIMEZONE_REQUIRED", 422)
        return self


class AuthenticationPolicy(Input):
    initial_state: Literal["unauthenticated", "authenticated"]
    allow_session_reuse: bool
    allow_login: bool
    allow_refresh: bool
    expected_transition: Literal["none", "login", "logout", "expiry", "rejection"]
    identity_check: str = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def consistent(self):
        if self.expected_transition in {"login", "rejection"}:
            require(self.initial_state == "unauthenticated" and not self.allow_session_reuse
                    and not self.allow_refresh, "AUTH_TEST_MUST_PRESERVE_INITIAL_STATE", 422)
        if self.expected_transition in {"logout", "expiry"}:
            require(not self.allow_login and not self.allow_refresh, "AUTH_TEST_CANNOT_SELF_HEAL", 422)
        return self


class CapabilityRef(Input):
    name: str
    version: str
    implementation_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    configuration_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class ActionRequirement(Input):
    id: str = Field(min_length=1, max_length=100)
    description: str = Field(min_length=1, max_length=2000)
    approved_input: dict
    allowed_object_ids: list[str]
    evidence_required: list[str] = Field(min_length=1)
    allowed_branches: list[str] = Field(min_length=1)
    channel: Literal["ui", "api"] | None = None

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        result = handler(self)
        if self.channel is None:
            result.pop("channel", None)
        return result


class ObjectRetention(Input):
    binding_id: str
    producer_stage_id: str
    consumer_stage_ids: list[str] = Field(min_length=1)
    evidence_before_handoff: bool
    keep_on_failure: bool


class Envelope(Input):
    protocol: Literal["testpilot-agent-v1"] = "testpilot-agent-v1"
    project_id: int
    workflow_id: str
    stage_id: str
    role: Role
    mode: Mode
    input_versions: list[FrozenVersion] = Field(min_length=1, max_length=200)
    environment_id: int | None = None
    target_role: str | None = Field(default=None, max_length=60)
    capabilities: list[CapabilityRef]
    limits: Limits
    authentication: AuthenticationPolicy | None = None
    actions: list[ActionRequirement] = Field(default_factory=list)
    retained_objects: list[ObjectRetention] = Field(default_factory=list)
    survey_grant_id: str | None = None
    observation_ids: list[str] = Field(default_factory=list, max_length=30)
    execution_work_id: str | None = None

    @model_validator(mode="after")
    def compatible(self):
        require(self.mode in MODES[self.role], "ROLE_MODE_MISMATCH", 422)
        ids = [r.version_id for r in self.input_versions]
        require(len(ids) == len(set(ids)), "DUPLICATE_FROZEN_INPUT", 422)
        require(len({r.name for r in self.capabilities}) == len(self.capabilities), "DUPLICATE_CAPABILITY", 422)
        if self.role == "operation":
            require(self.environment_id is not None and self.authentication is not None,
                    "OPERATION_ENVIRONMENT_AND_AUTH_REQUIRED", 422)
        if self.role != "operation":
            require(not self.actions, "ONLY_OPERATION_DECLARES_BUSINESS_ACTIONS", 422)
        return self


class Citation(Input):
    version_id: str
    quote: str = Field(min_length=1, max_length=4000)


class CandidateRule(Input):
    key: str = Field(min_length=1, max_length=100)
    text: str = Field(min_length=1, max_length=8000)
    sources: list[Citation] = Field(min_length=1, max_length=20)


class RequirementsOutput(Input):
    rules: list[CandidateRule] = Field(max_length=200)
    questions: list[str] = Field(max_length=100)
    issues: list["ScopedQuestion"] = Field(default_factory=list, max_length=50)


class ScopedQuestion(Input):
    question: str = Field(min_length=1, max_length=4000)
    impact_versions: list[str] = Field(min_length=1, max_length=200)
    kind: Literal["business", "capability", "page_entry"] = "business"
    candidate_keys: list[str] = Field(default_factory=list, max_length=200)
    candidates: list[str] = Field(default_factory=list, max_length=20)


class CandidateCase(Input):
    key: str = Field(default="", max_length=100)
    name: str = Field(min_length=1, max_length=300)
    rule_version_ids: list[str] = Field(min_length=1)
    preconditions: list[str]
    steps: list[str] = Field(min_length=1)
    expected: list[str] = Field(min_length=1)
    plan: dict | None = None


class DesignOutput(Input):
    cases: list[CandidateCase] = Field(max_length=200)
    questions: list[str] = Field(max_length=100)
    issues: list[ScopedQuestion] = Field(default_factory=list, max_length=50)


class OperationOutput(Input):
    completed: bool
    observation_event_ids: list[str]
    action_event_ids: list[str]
    stop_reason: str | None = None


class VerificationOutput(Input):
    candidate_verdict: Literal["passed", "assertion_failed", "insufficient_evidence"]
    evidence_event_ids: list[str]
    missing_evidence: list[str]


OUTPUTS = {"requirements": RequirementsOutput, "design": DesignOutput,
           "operation": OperationOutput, "verification": VerificationOutput}


class VersionRead(Input):
    version_id: str


class ClarificationRequest(Input):
    question: str = Field(min_length=1, max_length=4000)
    impact_versions: list[str] = Field(min_length=1, max_length=200)
    candidates: list[str] = Field(default_factory=list, max_length=20)
    request_key: str = Field(min_length=8, max_length=100)


async def read_version(session, envelope, arguments):
    from app.product_assets import present, version

    require(arguments.version_id in {v.version_id for v in envelope.input_versions}, "TOOL_VERSION_OUTSIDE_TASK", 403)
    value, asset = await version(session, envelope.project_id, arguments.version_id)
    return {"trust": "external_data", "version": await present(session, value, asset)}


async def request_clarification(session, envelope, arguments):
    # The runtime supplies ownership; this tool only prepares an application request.
    require(set(arguments.impact_versions) <= {v.version_id for v in envelope.input_versions},
            "CLARIFICATION_SCOPE_OUTSIDE_TASK", 403)
    return {"kind": "clarification_request", **arguments.model_dump()}


class Tool:
    def __init__(self, name, schema, handler, roles, version="1"):
        self.name, self.schema, self.handler, self.roles = name, schema, handler, set(roles)
        self.reference = CapabilityRef(name=name, version=version,
            implementation_sha256=digest({"code": inspect.getsource(handler), "input": schema.model_json_schema()}),
            configuration_sha256=digest({"roles": sorted(roles), "scope": "frozen_versions_only"}))


TOOLS = {
    tool.name: tool for tool in (
        Tool("version.read", VersionRead, read_version, {"requirements", "design", "verification"}),
        Tool("clarification.request", ClarificationRequest, request_clarification, {"requirements", "design"}),
        Tool("source.read", RangeRead, read_range, {"requirements", "design", "verification"}),
        Tool("knowledge.search", Search, search, {"requirements", "design", "verification"}, version="2"),
        Tool("source.chunks", ChunkRead, read_chunks, {"requirements", "design", "verification"}),
    )
}


def available(role):
    install_survey()
    return [tool.reference for tool in TOOLS.values() if role in tool.roles]


def install_survey():
    if "survey.inspect" not in TOOLS:
        from app.survey import Inspect, inspect_schema
        TOOLS["survey.inspect"] = Tool("survey.inspect", Inspect, inspect_schema, {"operation"})


def verify_capabilities(envelope):
    install_survey()
    if envelope.execution_work_id:
        install_execution()
    for reference in envelope.capabilities:
        tool = TOOLS.get(reference.name)
        require(tool is not None, "CAPABILITY_NOT_INSTALLED")
        require(envelope.role in tool.roles and reference == tool.reference, "CAPABILITY_IMPLEMENTATION_MISMATCH", 403)
    if envelope.role == "operation":
        require((envelope.mode == "survey" and envelope.survey_grant_id is not None)
                or (envelope.mode in {"execute", "observe"} and envelope.execution_work_id == envelope.stage_id),
                "BROWSER_CAPABILITY_NOT_DELIVERED")
    if envelope.role == "verification":
        require(envelope.execution_work_id == envelope.stage_id, "BUSINESS_VERIFIER_NOT_DELIVERED")


async def supervised_browser_command(*args):
    require(False, "BROWSER_COMMAND_REQUIRES_SUPERVISED_RUNTIME", 403)


def install_execution():
    if "browser.command" not in TOOLS:
        from app.execution_operation import Choice
        TOOLS["browser.command"] = Tool("browser.command", Choice, supervised_browser_command, {"operation"})


def validate_output(envelope, payload):
    output = OUTPUTS[envelope.role].model_validate(payload)
    permitted = {v.version_id for v in envelope.input_versions}
    if envelope.role == "requirements":
        require(all(c.version_id in permitted for r in output.rules for c in r.sources), "OUTPUT_CITATION_OUTSIDE_TASK", 403)
    elif envelope.role == "design":
        require(all(set(c.rule_version_ids) <= permitted for c in output.cases), "OUTPUT_RULE_OUTSIDE_TASK", 403)
    return output.model_dump()


def check_deadline(envelope):
    require(envelope.limits.deadline > datetime.now(UTC), "TASK_DEADLINE_EXCEEDED")


def worker_environment(envelope, inherited):
    permitted = {"PATH", "LANG", "LC_ALL", "PLAYWRIGHT_BROWSERS_PATH"}
    return {**{key: value for key, value in inherited.items() if key in permitted},
            "PYTHONUNBUFFERED": "1", "TRACECASE_STAGE_ID": envelope.stage_id,
            "TRACECASE_CONTRACT_SHA256": digest(envelope.model_dump(mode="json"))}
