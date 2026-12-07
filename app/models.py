"""ORM models: Project -> TestCase -> RunResult >- Run.

Mirrors the sample-pool -> run -> result shape (see design doc §5.3):
TestCase is the reusable pool, Run is one batch execution, RunResult is one
row per (run, case).
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import JSON, Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, LargeBinary, String, Text, UniqueConstraint, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def _utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class KnowledgeDocument(Base):
    __tablename__ = "knowledge_document"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("project.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    filename: Mapped[str] = mapped_column(String(200))
    version: Mapped[int] = mapped_column(Integer, default=1)
    source: Mapped[bytes] = mapped_column(LargeBinary)
    sha256: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    error_code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    index_signature: Mapped[str | None] = mapped_column(String(200), nullable=True)
    owner: Mapped[str | None] = mapped_column(String(32), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class KnowledgeChunk(Base):
    __tablename__ = "knowledge_chunk"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    document_id: Mapped[str] = mapped_column(ForeignKey("knowledge_document.id", ondelete="CASCADE"), index=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("project.id", ondelete="CASCADE"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    ordinal: Mapped[int] = mapped_column(Integer)
    page: Mapped[int | None] = mapped_column(Integer, nullable=True)
    line_start: Mapped[int | None] = mapped_column(Integer, nullable=True)
    line_end: Mapped[int | None] = mapped_column(Integer, nullable=True)
    text: Mapped[str] = mapped_column(Text)
    sha256: Mapped[str] = mapped_column(String(64))
    embedding: Mapped[list] = mapped_column(JSON)
    __table_args__ = (UniqueConstraint("document_id", "version", "ordinal"),)


class KnowledgeQuery(Base):
    __tablename__ = "knowledge_query"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("project.id", ondelete="CASCADE"), index=True)
    question_hash: Mapped[str] = mapped_column(String(64))
    mode: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(24))
    provenance: Mapped[list] = mapped_column(JSON)
    latency_ms: Mapped[int] = mapped_column(Integer)
    model: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class RequirementDraft(Base):
    __tablename__ = "requirement_draft"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("project.id", ondelete="CASCADE"), index=True)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(32), default="draft")
    scope: Mapped[str] = mapped_column(Text)
    documents: Mapped[list] = mapped_column(JSON)
    sources: Mapped[list] = mapped_column(JSON)
    content: Mapped[dict] = mapped_column(JSON)
    metrics: Mapped[dict] = mapped_column(JSON)
    review: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    case_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class ReportPreference(Base):
    __tablename__ = "report_preference"
    user_id: Mapped[int] = mapped_column(ForeignKey("app_user.id", ondelete="CASCADE"), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("project.id", ondelete="CASCADE"), primary_key=True)
    environment_id: Mapped[int] = mapped_column(ForeignKey("environment.id", ondelete="CASCADE"), primary_key=True)
    language: Mapped[str | None] = mapped_column(String(8))
    revision: Mapped[int] = mapped_column(Integer)


class ProjectMemory(Base):
    __tablename__ = "project_memory"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("project.id", ondelete="CASCADE"), index=True)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(16), default="draft")
    rule: Mapped[dict] = mapped_column(JSON)
    source: Mapped[dict] = mapped_column(JSON)
    review: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    review_history: Mapped[list | None] = mapped_column(JSON, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Project(Base):
    __tablename__ = "project"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    base_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    # GitLab project this project's issues sync with (numeric id or "group/path"); the
    # access token lives in an encrypted Credential (type="gitlab_token").
    gitlab_project: Mapped[str | None] = mapped_column(String(400), nullable=True)
    # Feishu group chat bound to this project: the bot routes runs/pushes results
    # here, and problems raised in this chat attach to this project (no LLM guess).
    feishu_chat_id: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    # Feishu Bitable (多维表格) this project mirrors its feedback into (one table
    # per project). Parsed from the pasted base URL: app_token + table_id.
    feishu_bitable_app_token: Mapped[str | None] = mapped_column(String(120), nullable=True)
    feishu_bitable_table_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    # per-project run tuning; None => fall back to the server defaults
    case_timeout_s: Mapped[int | None] = mapped_column(Integer, nullable=True)
    case_max_steps: Mapped[int | None] = mapped_column(Integer, nullable=True)
    run_concurrency: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # the project's role vocabulary for multi-account auth (e.g. ["requester","approver"])
    roles: Mapped[list] = mapped_column(JSON, default=list)
    # storage_state JSON for logged-in sessions; encrypt before persisting in prod
    login_state: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class Environment(Base):
    """A target environment for a project (dev/test/prod): its own base_url and accounts.
    A run picks an environment; base_url + (env,role)->account resolve from it."""

    __tablename__ = "environment"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("project.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    base_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class TestCase(Base):
    __tablename__ = "test_case"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("project.id"), nullable=False, index=True)
    # readable id (e.g. TC-001), auto-assigned per project on create
    case_key: Mapped[str | None] = mapped_column(String(50), nullable=True)
    name: Mapped[str] = mapped_column(String(300), nullable=False)
    module: Mapped[str | None] = mapped_column(String(200), nullable=True)  # section / grouping
    priority: Mapped[str] = mapped_column(String(10), default="P2")  # P0|P1|P2|P3
    type: Mapped[str] = mapped_column(
        String(20), default="functional"
    )  # functional|smoke|regression|acceptance|negative
    status: Mapped[str] = mapped_column(String(20), default="active")  # draft|active|deprecated
    owner: Mapped[str | None] = mapped_column(String(120), nullable=True)
    # role this case executes as (multi-account auth); null => project default account
    role: Mapped[str | None] = mapped_column(String(60), nullable=True)
    references: Mapped[str] = mapped_column(Text, default="")  # linked requirements / tickets
    preconditions: Mapped[str] = mapped_column(Text, default="")
    # the natural-language task the browser agent actually executes
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    # structured steps kept as human documentation: [{"action": str, "expected": str}]
    steps: Mapped[list] = mapped_column(JSON, default=list)
    test_data: Mapped[str] = mapped_column(Text, default="")
    expected: Mapped[str] = mapped_column(Text, nullable=False, default="")
    assertions: Mapped[list | None] = mapped_column(JSON, nullable=True)
    start_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    tags: Mapped[list] = mapped_column(JSON, default=list)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)  # included in "run all enabled"
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class Run(Base):
    __tablename__ = "run"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("project.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(300), nullable=False)
    case_ids: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(
        String(20), default="pending"
    )  # pending|running|completed|failed|cancelled
    concurrency: Mapped[int] = mapped_column(Integer, default=2)
    total_count: Mapped[int] = mapped_column(Integer, default=0)
    processed_count: Mapped[int] = mapped_column(Integer, default=0)
    passed_count: Mapped[int] = mapped_column(Integer, default=0)
    summary: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # suite this run belongs to (nullable — ad-hoc runs have none), who actually ran it,
    # and how it was triggered.
    suite_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    ran_by_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    trigger: Mapped[str] = mapped_column(String(20), default="manual")  # manual | suite
    environment_id: Mapped[int | None] = mapped_column(Integer, nullable=True)  # target env
    created_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    memory_case_id: Mapped[int | None] = mapped_column(Integer)
    memory_selected: Mapped[list | None] = mapped_column(JSON(none_as_null=True))
    memory_applied: Mapped[list | None] = mapped_column(JSON)
    memory_checks: Mapped[list | None] = mapped_column(JSON)


class ExecutionTrace(Base):
    """B12 observations, never execution ownership or a source of business verdicts."""

    __tablename__ = "execution_trace"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("run.id", ondelete="CASCADE"), index=True)
    case_id: Mapped[int] = mapped_column(Integer, index=True)
    worker_id: Mapped[str] = mapped_column(String(200))
    state: Mapped[str] = mapped_column(String(24), default="running", index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)


class CancellationRequest(Base):
    __tablename__ = "cancellation_request"
    run_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    actor: Mapped[str] = mapped_column(String(255))
    state: Mapped[str] = mapped_column(String(20), default="requested")
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class CancellationCase(Base):
    __tablename__ = "cancellation_case"
    __table_args__ = (UniqueConstraint("run_id", "case_id"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    run_id: Mapped[int] = mapped_column(Integer, index=True)
    case_id: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(20), default="active", index=True)
    owner: Mapped[str] = mapped_column(String(200))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    reason: Mapped[str | None] = mapped_column(String(80), nullable=True)
    resolution: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class RecoveryPolicy(Base):
    __tablename__ = "recovery_policy"
    run_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    safety: Mapped[str] = mapped_column(String(16), default="review")
    source_execution: Mapped[str | None] = mapped_column(String(32), nullable=True, unique=True)
    depth: Mapped[int] = mapped_column(Integer, default=0)
    case_hashes: Mapped[dict] = mapped_column(JSON, default=dict)


class RecoveryExecution(Base):
    __tablename__ = "recovery_execution"
    __table_args__ = (UniqueConstraint("run_id", "case_id"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    run_id: Mapped[int] = mapped_column(Integer, index=True)
    case_id: Mapped[int] = mapped_column(Integer)
    case_created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    fingerprint: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(20), default="active", index=True)
    safety: Mapped[str] = mapped_column(String(16), default="review")
    owner: Mapped[str] = mapped_column(String(200))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    heartbeat_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    reason: Mapped[str | None] = mapped_column(String(80), nullable=True)
    retry_run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    resolution: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class SubmissionGate(Base):
    __tablename__ = "submission_gate"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, default=0)


class RunSubmission(Base):
    __tablename__ = "run_submission"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    key_hash: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    run_id: Mapped[int | None] = mapped_column(Integer, nullable=True, unique=True)
    mode: Mapped[str] = mapped_column(String(16))
    response: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class DeliveryCase(Base):
    """Immutable delivery identity; retained on Run deletion to reject late messages."""

    __tablename__ = "delivery_case"
    __table_args__ = (UniqueConstraint("run_id", "case_id"), {"sqlite_autoincrement": True})
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    submission_id: Mapped[str] = mapped_column(String(32), index=True)
    run_id: Mapped[int] = mapped_column(Integer, index=True)
    case_id: Mapped[int] = mapped_column(Integer)
    case_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    mode: Mapped[str] = mapped_column(String(16))
    state: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    publish_token: Mapped[str | None] = mapped_column(String(32), nullable=True)
    execution_token: Mapped[str | None] = mapped_column(String(32), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, index=True)
    error: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class ScheduledCase(Base):
    """B06 durable local dispatch tickets; no FK so deleted work retains its slot."""

    __tablename__ = "scheduled_case"
    __table_args__ = (UniqueConstraint("run_id", "case_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(Integer, index=True)
    project_id: Mapped[int] = mapped_column(Integer, index=True)
    case_id: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    reason: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class ModelQuotaPool(Base):
    __tablename__ = "model_quota_pool"
    endpoint_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    capacity: Mapped[int] = mapped_column(Integer)
    revision: Mapped[int] = mapped_column(Integer, default=0)
    leases: Mapped[dict] = mapped_column(JSON, default=dict)


class AccountLeasePool(Base):
    """One CAS row per canonical site; unknown identities conflict with all accounts."""

    __tablename__ = "account_lease_pool"
    site: Mapped[str] = mapped_column(String(64), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, default=0)
    leases: Mapped[dict] = mapped_column(JSON, default=dict)


class SchedulerState(Base):
    __tablename__ = "scheduler_state"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, default=0)
    cursor: Mapped[int] = mapped_column(Integer, default=0)


class TestSuite(Base):
    """A named, reusable selection of test cases with an owner and a default runner.
    Runs are executions of a suite; a suite carries the accountability + reminder cadence."""

    __tablename__ = "test_suite"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("project.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(300), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="")
    selection_mode: Mapped[str] = mapped_column(String(10), default="cases")  # cases | tags
    case_ids: Mapped[list] = mapped_column(JSON, default=list)
    tag_filter: Mapped[list] = mapped_column(JSON, default=list)
    owner_user_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"), nullable=True)
    runner_user_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"), nullable=True)
    cadence: Mapped[str] = mapped_column(
        String(10), default="none"
    )  # none|daily|weekly|biweekly|monthly
    environment_id: Mapped[int | None] = mapped_column(Integer, nullable=True)  # default env
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class Notification(Base):
    """An in-app notification for a user; `emailed` records whether the same event was
    also sent by email (so a resend/backfill doesn't double-mail)."""

    __tablename__ = "notification"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("app_user.id"), nullable=False, index=True)
    # assigned|reminder_due|reminder_overdue|run_done|issue_assigned|issue_fixed|verified
    type: Mapped[str] = mapped_column(String(30), nullable=False)
    title: Mapped[str] = mapped_column(String(400), nullable=False)
    body: Mapped[str] = mapped_column(Text, default="")
    link: Mapped[str | None] = mapped_column(String(500), nullable=True)  # in-app route
    suite_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    issue_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    emailed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, index=True
    )


class Issue(Base):
    """A bug/issue tracked on the Kanban board, usually opened from a failed result."""

    __tablename__ = "issue"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("project.id"), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(400), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(
        String(20), default="open"
    )  # open|in_progress|fixed|verified|closed
    severity: Mapped[str] = mapped_column(String(20), default="medium")  # low|medium|high|critical
    assignee: Mapped[str | None] = mapped_column(
        String(120), nullable=True
    )  # legacy display/GitLab
    assignee_user_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"), nullable=True)
    labels: Mapped[list] = mapped_column(JSON, default=list)
    # provenance: the failing case/run/result this issue came from (nullable, no FK so
    # deleting a case/run doesn't cascade the issue away)
    case_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    result_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # GitLab sync state: iid within the mapped GitLab project, a snapshot of that project
    # ref, the last time we reconciled, and a hash of the last-synced field set (so the
    # poller can tell whether the GitLab side actually changed).
    gitlab_iid: Mapped[int | None] = mapped_column(Integer, nullable=True)
    gitlab_project: Mapped[str | None] = mapped_column(String(400), nullable=True)
    # Row id in the project's Feishu Bitable defect table (all issues mirror there).
    bitable_record_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_sync_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


    defect_source: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    defect_source_sha256: Mapped[str | None] = mapped_column(String(64))
    defect_revision: Mapped[int | None] = mapped_column(Integer)
    defect_classification: Mapped[str | None] = mapped_column(String(24))
    defect_state: Mapped[str | None] = mapped_column(String(24))
    defect_fixed_build: Mapped[str | None] = mapped_column(String(200))


class DeliveryDecision(Base):
    __tablename__ = "delivery_decision"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("project.id"), index=True)
    subject: Mapped[str] = mapped_column(String(100), index=True)
    payload: Mapped[dict] = mapped_column(JSON)
    sha256: Mapped[str] = mapped_column(String(64))
    request_key: Mapped[str] = mapped_column(String(100), unique=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class DefectRetest(Base):
    __tablename__ = "defect_retest"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    issue_id: Mapped[int] = mapped_column(ForeignKey("issue.id"), index=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("project.id"), index=True)
    plan_id: Mapped[str] = mapped_column(ForeignKey("execution_plan.id"))
    case_version_id: Mapped[str] = mapped_column(ForeignKey("product_version.id"))
    build_id: Mapped[str] = mapped_column(String(200))
    binding_id: Mapped[str] = mapped_column(ForeignKey("execution_binding.id"), unique=True)
    flow_id: Mapped[str | None] = mapped_column(ForeignKey("execution_flow.id"), nullable=True, unique=True)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    request_key: Mapped[str] = mapped_column(String(100), unique=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class IssueComment(Base):
    __tablename__ = "issue_comment"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    issue_id: Mapped[int] = mapped_column(ForeignKey("issue.id"), nullable=False, index=True)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    author: Mapped[str | None] = mapped_column(String(120), nullable=True)
    # set when this comment originated from (or was mirrored to) a GitLab note — dedupes
    # the poller so a pulled note isn't pushed back and vice-versa.
    gitlab_note_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class FeedbackItem(Base):
    """A problem/question raised in a Feishu chat, collected by the bot.

    Every recorded message lands here first; bug/feature items are then promoted
    to an ``Issue`` (see app.feishu) with ``issue_id`` back-linking the promotion.
    ``feishu_message_id`` is unique so Feishu retries can't double-record.
    """

    __tablename__ = "feedback_item"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(String(20), default="feishu")
    feishu_message_id: Mapped[str | None] = mapped_column(String(120), nullable=True, unique=True)
    chat_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    chat_type: Mapped[str | None] = mapped_column(String(20), nullable=True)  # group/p2p
    sender_id: Mapped[str | None] = mapped_column(String(120), nullable=True)  # open_id
    sender_name: Mapped[str | None] = mapped_column(String(255), nullable=True)

    content: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str | None] = mapped_column(String(400), nullable=True)
    category: Mapped[str] = mapped_column(String(20), default="other")  # bug/question/feature/other
    severity: Mapped[str] = mapped_column(String(20), default="medium")  # low/medium/high/critical

    answer: Mapped[str | None] = mapped_column(Text, nullable=True)
    answered: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(20), default="open")  # open/resolved/ignored

    # Auto-identified project + the Issue it was promoted into (both nullable).
    project_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    issue_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Record id in the project's Feishu Bitable (for status write-back). Null until synced.
    bitable_record_id: Mapped[str | None] = mapped_column(String(120), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class Credential(Base):
    """A stored, encrypted login for a project's app-under-test.

    type=storage_state -> `secret` is an encrypted storage_state JSON (a captured,
      expiring browser session).
    type=password -> `secret` is an encrypted password for `username` (a dedicated
      robot/test account used for self-login).
    `secret` is always ciphertext (see app.crypto); it is never returned by the API.
    """

    __tablename__ = "credential"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("project.id"), nullable=False, index=True)
    type: Mapped[str] = mapped_column(String(20), nullable=False)  # storage_state | password
    # role this account plays (multi-account auth); null = general/default account
    role: Mapped[str | None] = mapped_column(String(60), nullable=True)
    # environment this account belongs to (null = usable in any environment)
    environment_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    label: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    username: Mapped[str | None] = mapped_column(String(200), nullable=True)
    secret: Mapped[str] = mapped_column(Text, nullable=False)  # ciphertext
    # captured, reusable session bundle (encrypted JSON) for a password account, so cases
    # restore it instead of prompt-logging in every time. Captured on first use
    # (single-flight); re-captured reactively on auth failure (P3). Null until first capture.
    session_bundle: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # account health: flipped false when a run using it fails to log in; recover by a
    # manual re-check (server re-login) or a passing run.
    healthy: Mapped[bool] = mapped_column(Boolean, default=True)
    last_error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class RunResult(Base):
    __tablename__ = "run_result"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("run.id"), nullable=False, index=True)
    case_id: Mapped[int] = mapped_column(ForeignKey("test_case.id"), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(20), default="error")  # passed|failed|error
    attempts: Mapped[int] = mapped_column(Integer, default=1)
    flaky: Mapped[bool] = mapped_column(Boolean, default=False)  # passed only after a retry
    video_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    trace_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    steps: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # per-step LLM diagnostics: [{i, action, thought, result, error, screenshot}]
    diagnostics: Mapped[list | None] = mapped_column(JSON, nullable=True)
    judge_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    verdict: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    terminal_evidence: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    execution_modes: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    diagnosis: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    final_answer: Mapped[str | None] = mapped_column(Text, nullable=True)
    # which account/role this case actually ran as (multi-account audit), e.g. "approver · 主管A"
    account_label: Mapped[str | None] = mapped_column(String(200), nullable=True)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    # Heartbeat, not bookkeeping: a running case rewrites `diagnostics` after every browser
    # step, so this is the last sign of life from the worker driving it. That is what lets
    # reconcile_stale_runs tell a slow case from a case whose worker died.
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )

    review_identity: Mapped[str | None] = mapped_column(String(32))
    review_status: Mapped[str | None] = mapped_column(String(20))
    review_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    review_view: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    fault_revision: Mapped[int | None] = mapped_column(Integer)
    fault_version: Mapped[int | None] = mapped_column(Integer)
    fault_checkpoint: Mapped[list | None] = mapped_column(JSON(none_as_null=True))
    fault_view: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))


class BrowserPool(Base):
    __tablename__ = "browser_pool"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    capacity: Mapped[int] = mapped_column(Integer, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, default=0)
    leases: Mapped[dict] = mapped_column(JSON, default=dict)


class RunAttempt(Base):
    __tablename__ = "run_attempt"
    __table_args__ = (UniqueConstraint("result_id", "number", name="uq_attempt_result_number"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    result_id: Mapped[int] = mapped_column(ForeignKey("run_result.id", ondelete="CASCADE"), index=True)
    number: Mapped[int] = mapped_column(Integer, nullable=False)
    trigger: Mapped[str] = mapped_column(String(40), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="running")
    worker_id: Mapped[str] = mapped_column(String(255), nullable=False)
    snapshot: Mapped[dict] = mapped_column(JSON, nullable=False)
    snapshot_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    video_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    trace_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    steps: Mapped[list | None] = mapped_column(JSON, nullable=True)
    diagnostics: Mapped[list | None] = mapped_column(JSON, nullable=True)
    diagnosis: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    judge_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    verdict: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    terminal_evidence: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    execution_modes: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    final_answer: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


# ---- accounts / RBAC (Phase 1: tables only; enforcement flag-gated) ----
class User(Base):
    __tablename__ = "app_user"  # "user" is reserved in Postgres

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(255), nullable=False, unique=True, index=True)
    name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)  # None until set
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)  # system admin
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # NULL = has never been through (or dismissed) the guided first-run flow, so it
    # opens on their next sign-in. Existing rows are NULL, which is deliberate:
    # everyone sees it once.
    onboarded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ProjectMember(Base):
    __tablename__ = "project_member"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("project.id"), nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("app_user.id"), nullable=False, index=True)
    role: Mapped[str] = mapped_column(String(20), default="viewer")  # owner|editor|viewer
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class Invite(Base):
    __tablename__ = "invite"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    token: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    # optional project this invite grants membership to, with a role
    project_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    project_role: Mapped[str] = mapped_column(String(20), default="editor")
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)  # invite as system admin
    invited_by: Mapped[int | None] = mapped_column(Integer, nullable=True)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class AppSetting(Base):
    """Admin-managed system settings (e.g. the global GitLab token). Values that are
    secret are stored encrypted (see app.crypto); `secret` marks those rows."""

    __tablename__ = "app_setting"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False, default="")
    secret: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class ExecutionFlow(Base):
    __tablename__ = "execution_flow"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("project.id"), index=True)
    plan_id: Mapped[str] = mapped_column(ForeignKey("execution_plan.id"), index=True)
    descriptor: Mapped[dict] = mapped_column(JSON)
    sha256: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(24))
    revision: Mapped[int] = mapped_column(Integer, default=1)
    request_key: Mapped[str] = mapped_column(String(100), unique=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class ExecutionNode(Base):
    __tablename__ = "execution_node"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    flow_id: Mapped[str] = mapped_column(ForeignKey("execution_flow.id"), index=True)
    key: Mapped[str] = mapped_column(String(100))
    stage_id: Mapped[str | None] = mapped_column(ForeignKey("workflow_stage.id"), nullable=True, unique=True)
    state: Mapped[str] = mapped_column(String(24))
    reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    binding_ids: Mapped[list] = mapped_column(JSON)
    outputs: Mapped[dict] = mapped_column(JSON, default=dict)
    evidence_sealed: Mapped[bool] = mapped_column(Boolean, default=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reserved_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    __table_args__ = (UniqueConstraint("flow_id", "key"),)


class ExecutionResource(Base):
    __tablename__ = "execution_resource"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(24))
    owners: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class ExecutionBinding(Base):
    __tablename__ = "execution_binding"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("project.id"), index=True)
    target_id: Mapped[str] = mapped_column(ForeignKey("execution_target.id"), index=True)
    plan_id: Mapped[str] = mapped_column(ForeignKey("execution_plan.id"), index=True)
    case_version_id: Mapped[str] = mapped_column(ForeignKey("product_version.id"))
    service_id: Mapped[str | None] = mapped_column(ForeignKey("delivery_service_job.id"), nullable=True)
    namespace: Mapped[str] = mapped_column(String(64))
    object_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    state: Mapped[str] = mapped_column(String(24))
    descriptor: Mapped[dict] = mapped_column(JSON)
    sha256: Mapped[str] = mapped_column(String(64))
    initial_facts: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    consumers: Mapped[dict] = mapped_column(JSON, default=dict)
    evidence_sealed: Mapped[bool] = mapped_column(Boolean, default=False)
    keep_on_failure: Mapped[bool] = mapped_column(Boolean, default=True)
    history: Mapped[list] = mapped_column(JSON, default=list)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    request_key: Mapped[str] = mapped_column(String(100), unique=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    __table_args__ = (
        Index("uq_execution_binding_object", "target_id", "object_id", unique=True,
              sqlite_where=text("object_id <> 'catalog'"), postgresql_where=text("object_id <> 'catalog'")),
        Index("uq_execution_binding_catalog", "target_id", "namespace", "object_id", unique=True,
              sqlite_where=text("object_id = 'catalog'"), postgresql_where=text("object_id = 'catalog'")),
    )


class ExecutionTarget(Base):
    __tablename__ = "execution_target"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("project.id"), index=True)
    environment_id: Mapped[int] = mapped_column(ForeignKey("environment.id"), unique=True)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    configuration: Mapped[dict] = mapped_column(JSON)
    credentials: Mapped[str] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class ExecutionEvidence(Base):
    __tablename__ = "execution_evidence"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("project.id"), index=True)
    stage_id: Mapped[str] = mapped_column(ForeignKey("workflow_stage.id"), index=True)
    payload: Mapped[dict] = mapped_column(JSON)
    sha256: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class SurveyGrant(Base):
    __tablename__ = "survey_grant"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("project.id"), index=True)
    payload: Mapped[dict] = mapped_column(JSON)
    sha256: Mapped[str] = mapped_column(String(64))
    credentials: Mapped[str | None] = mapped_column(Text, nullable=True)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    created_by: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class SurveyCapture(Base):
    __tablename__ = "survey_capture"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    stage_id: Mapped[str] = mapped_column(ForeignKey("workflow_stage.id"), index=True)
    attempt: Mapped[int] = mapped_column(Integer)
    payload: Mapped[dict] = mapped_column(JSON)
    sha256: Mapped[str] = mapped_column(String(64))
    screenshot: Mapped[bytes] = mapped_column(LargeBinary)
    screenshot_sha256: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class DraftPublication(Base):
    __tablename__ = "draft_publication"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    stage_id: Mapped[str] = mapped_column(ForeignKey("workflow_stage.id"), index=True)
    payload: Mapped[dict] = mapped_column(JSON)
    sha256: Mapped[str] = mapped_column(String(64))
    request_key: Mapped[str] = mapped_column(String(100), unique=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class DesignIssue(Base):
    __tablename__ = "design_issue"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("project.id"), index=True)
    stage_id: Mapped[str] = mapped_column(ForeignKey("workflow_stage.id"), index=True)
    question: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(24))
    scope: Mapped[dict] = mapped_column(JSON)
    state: Mapped[str] = mapped_column(String(24))
    revision: Mapped[int] = mapped_column(Integer, default=1)
    answer: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    request_key: Mapped[str] = mapped_column(String(100), unique=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class ChangeImpact(Base):
    __tablename__ = "change_impact"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("project.id"), index=True)
    payload: Mapped[dict] = mapped_column(JSON)
    sha256: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class ExecutionPlan(Base):
    __tablename__ = "execution_plan"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("project.id"), index=True)
    payload: Mapped[dict] = mapped_column(JSON)
    sha256: Mapped[str] = mapped_column(String(64))
    request_key: Mapped[str] = mapped_column(String(100), unique=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class PlanCheck(Base):
    __tablename__ = "plan_check"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    plan_id: Mapped[str] = mapped_column(ForeignKey("execution_plan.id"), index=True)
    payload: Mapped[dict] = mapped_column(JSON)
    sha256: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class ProductAsset(Base):
    __tablename__ = "product_asset"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("project.id"), index=True)
    kind: Mapped[str] = mapped_column(String(20))
    revision: Mapped[int] = mapped_column(Integer, default=0)
    legacy_key: Mapped[str | None] = mapped_column(String(120), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    __table_args__ = (UniqueConstraint("project_id", "legacy_key"),)


class ProductVersion(Base):
    __tablename__ = "product_version"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    asset_id: Mapped[str] = mapped_column(ForeignKey("product_asset.id"), index=True)
    number: Mapped[int] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String(300))
    content: Mapped[dict] = mapped_column(JSON)
    source: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    sha256: Mapped[str] = mapped_column(String(64))
    origin: Mapped[str] = mapped_column(String(32))
    created_by: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    __table_args__ = (UniqueConstraint("asset_id", "number"),)


class ProductDependency(Base):
    __tablename__ = "product_dependency"
    version_id: Mapped[str] = mapped_column(ForeignKey("product_version.id"), primary_key=True)
    source_version_id: Mapped[str] = mapped_column(ForeignKey("product_version.id"), primary_key=True)


class ProductReview(Base):
    __tablename__ = "product_review"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    version_id: Mapped[str] = mapped_column(ForeignKey("product_version.id"))
    purpose: Mapped[str] = mapped_column(String(30))
    decision: Mapped[str] = mapped_column(String(16))
    actor: Mapped[str] = mapped_column(String(100))
    reason: Mapped[str] = mapped_column(Text)
    request_key: Mapped[str] = mapped_column(String(100), unique=True)
    request_sha256: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    coverage_payload: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    coverage_sha256: Mapped[str | None] = mapped_column(String(64))
    __table_args__ = (
        CheckConstraint("(coverage_payload IS NULL) = (coverage_sha256 IS NULL)", name="review_coverage_complete"),
        Index("ix_product_review_version_created_id", "version_id", "created_at", "id"),
    )


class WorkflowInstance(Base):
    __tablename__ = "workflow_instance"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("project.id"), index=True)
    name: Mapped[str] = mapped_column(String(300))
    input_versions: Mapped[list] = mapped_column(JSON)
    created_by: Mapped[str] = mapped_column(String(100))
    request_key: Mapped[str] = mapped_column(String(100), unique=True)
    request_sha256: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class WorkflowStage(Base):
    __tablename__ = "workflow_stage"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workflow_id: Mapped[str] = mapped_column(ForeignKey("workflow_instance.id"), index=True)
    role: Mapped[str] = mapped_column(String(24))
    mode: Mapped[str] = mapped_column(String(24))
    state: Mapped[str] = mapped_column(String(24), index=True)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    attempt: Mapped[int] = mapped_column(Integer, default=0)
    contract: Mapped[dict] = mapped_column(JSON)
    contract_sha256: Mapped[str] = mapped_column(String(64))
    owner: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(120), nullable=True)
    output: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    request_key: Mapped[str] = mapped_column(String(100), unique=True)
    request_sha256: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    work_project_id: Mapped[int | None] = mapped_column(ForeignKey("project.id"))
    work_plan_id: Mapped[str | None] = mapped_column(ForeignKey("execution_plan.id"), index=True)
    work_case_version_id: Mapped[str | None] = mapped_column(ForeignKey("product_version.id"))
    work_descriptor: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    work_sha256: Mapped[str | None] = mapped_column(String(64))
    work_result: Mapped[dict | None] = mapped_column(JSON)
    work_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (Index("ix_workflow_stage_work_project_created", "work_project_id", "work_created_at"),)


class WorkflowTodo(Base):
    __tablename__ = "workflow_todo"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    stage_id: Mapped[str] = mapped_column(ForeignKey("workflow_stage.id"), index=True)
    kind: Mapped[str] = mapped_column(String(30))
    state: Mapped[str] = mapped_column(String(20), default="open")
    revision: Mapped[int] = mapped_column(Integer, default=1)
    question: Mapped[str] = mapped_column(Text)
    input_versions: Mapped[list] = mapped_column(JSON)
    impact_versions: Mapped[list] = mapped_column(JSON)
    candidates: Mapped[list] = mapped_column(JSON)
    answer: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    request_key: Mapped[str] = mapped_column(String(100), unique=True)
    request_sha256: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class WorkflowEvent(Base):
    __tablename__ = "workflow_event"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workflow_id: Mapped[str] = mapped_column(ForeignKey("workflow_instance.id"), index=True)
    stage_id: Mapped[str | None] = mapped_column(ForeignKey("workflow_stage.id"), nullable=True)
    event: Mapped[str] = mapped_column(String(40))
    actor: Mapped[str] = mapped_column(String(100))
    data: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class WorkflowAction(Base):
    __tablename__ = "workflow_action"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    stage_id: Mapped[str] = mapped_column(ForeignKey("workflow_stage.id"), index=True)
    attempt: Mapped[int] = mapped_column(Integer)
    action_key: Mapped[str] = mapped_column(String(100))
    state: Mapped[str] = mapped_column(String(30))
    intent: Mapped[dict] = mapped_column(JSON)
    evidence: Mapped[list] = mapped_column(JSON, default=list)
    protected: Mapped[bool] = mapped_column(Boolean, default=True)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    __table_args__ = (UniqueConstraint("stage_id", "attempt", "action_key"),)


class WorkflowBudget(Base):
    __tablename__ = "workflow_budget"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    workflow_id: Mapped[str] = mapped_column(ForeignKey("workflow_instance.id"), index=True)
    stage_id: Mapped[str | None] = mapped_column(ForeignKey("workflow_stage.id"), nullable=True)
    limits: Mapped[dict] = mapped_column(JSON)
    calls: Mapped[int] = mapped_column(Integer, default=0)
    tokens: Mapped[int] = mapped_column(Integer, default=0)
    reserved: Mapped[int] = mapped_column(Integer, default=0)


class WorkflowModelCall(Base):
    __tablename__ = "workflow_model_call"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    stage_id: Mapped[str] = mapped_column(ForeignKey("workflow_stage.id"), index=True)
    owner: Mapped[str] = mapped_column(String(64))
    request_key: Mapped[str] = mapped_column(String(100), unique=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    allowance: Mapped[int] = mapped_column(Integer)
    used_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    state: Mapped[str] = mapped_column(String(20), default="reserved")
    context_id: Mapped[str] = mapped_column(ForeignKey("workflow_context.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    response_id: Mapped[str | None] = mapped_column(String(32))
    response_payload: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    response_sha256: Mapped[str | None] = mapped_column(String(64))
    response_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        CheckConstraint(
            "(response_id IS NULL) = (response_payload IS NULL) AND "
            "(response_id IS NULL) = (response_sha256 IS NULL) AND "
            "(response_id IS NULL) = (response_created_at IS NULL)",
            name="model_call_response_complete",
        ),
        Index("uq_workflow_model_call_response_id", "response_id", unique=True),
        Index(
            "ix_workflow_model_call_stage_response", "stage_id", "response_created_at", "response_id",
            sqlite_where=text("response_id IS NOT NULL"), postgresql_where=text("response_id IS NOT NULL"),
        ),
    )


class WorkflowContext(Base):
    __tablename__ = "workflow_context"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    stage_id: Mapped[str] = mapped_column(ForeignKey("workflow_stage.id"), index=True)
    attempt: Mapped[int] = mapped_column(Integer)
    payload: Mapped[dict] = mapped_column(JSON)
    sha256: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class RetentionRecord(Base):
    __tablename__ = "retention_record"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("project.id"), index=True)
    kind: Mapped[str] = mapped_column(String(24))
    object_key: Mapped[str] = mapped_column(String(1024))
    title: Mapped[str] = mapped_column(String(300))
    state: Mapped[str] = mapped_column(String(20))
    revision: Mapped[int] = mapped_column(Integer, default=1)
    deleted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    retain_until: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    actor: Mapped[str] = mapped_column(String(100))
    reason: Mapped[str] = mapped_column(String(2000))
    history: Mapped[list] = mapped_column(JSON)
    __table_args__ = (UniqueConstraint("project_id", "kind", "object_key"),)


class WorkflowQueueGate(Base):
    __tablename__ = "workflow_queue_gate"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    epoch: Mapped[str] = mapped_column(String(32))
    revision: Mapped[int] = mapped_column(Integer, default=1)
    configuration: Mapped[dict] = mapped_column(JSON)
    scheduler_state: Mapped[dict] = mapped_column(JSON, default=dict)


class WorkflowDispatch(Base):
    __tablename__ = "workflow_dispatch"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    stage_id: Mapped[str | None] = mapped_column(ForeignKey("workflow_stage.id"), index=True, nullable=True)
    service_id: Mapped[str | None] = mapped_column(ForeignKey("delivery_service_job.id"), index=True, nullable=True)
    generation: Mapped[int] = mapped_column(Integer)
    epoch: Mapped[str] = mapped_column(String(32))
    queue: Mapped[str] = mapped_column(String(24))
    handler: Mapped[str] = mapped_column(String(40))
    payload: Mapped[dict] = mapped_column(JSON)
    state: Mapped[str] = mapped_column(String(24), index=True)
    publish_owner: Mapped[str | None] = mapped_column(String(64), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[str | None] = mapped_column(String(120), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    __table_args__ = (UniqueConstraint("stage_id", "generation"), UniqueConstraint("service_id", "generation"),
        CheckConstraint("(stage_id IS NOT NULL AND service_id IS NULL) OR (stage_id IS NULL AND service_id IS NOT NULL)",
                        name="dispatch_single_target"))


class MaterialUpload(Base):
    __tablename__ = "material_upload"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("project.id"), index=True)
    filename: Mapped[str] = mapped_column(String(200))
    title: Mapped[str] = mapped_column(String(300))
    source: Mapped[bytes] = mapped_column(LargeBinary)
    source_sha256: Mapped[str] = mapped_column(String(64))
    target_asset_id: Mapped[str | None] = mapped_column(ForeignKey("product_asset.id"), nullable=True)
    expected_revision: Mapped[int] = mapped_column(Integer)
    created_by: Mapped[str] = mapped_column(String(100))
    request_key: Mapped[str] = mapped_column(String(100), unique=True)
    request_sha256: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class DeliveryServiceJob(Base):
    __tablename__ = "delivery_service_job"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("project.id"), index=True)
    upload_id: Mapped[str | None] = mapped_column(ForeignKey("material_upload.id"), index=True, nullable=True)
    version_id: Mapped[str | None] = mapped_column(ForeignKey("product_version.id"), index=True, nullable=True)
    handler: Mapped[str] = mapped_column(String(40))
    contract: Mapped[dict] = mapped_column(JSON)
    contract_sha256: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(24), index=True)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    attempt: Mapped[int] = mapped_column(Integer, default=0)
    owner: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(120), nullable=True)
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    request_key: Mapped[str] = mapped_column(String(100), unique=True)
    request_sha256: Mapped[str] = mapped_column(String(64))
    history: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    __table_args__ = (CheckConstraint("(upload_id IS NOT NULL AND version_id IS NULL) OR (upload_id IS NULL AND version_id IS NOT NULL)", name="service_single_input"),)


class MaterialParse(Base):
    __tablename__ = "material_parse"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    upload_id: Mapped[str] = mapped_column(ForeignKey("material_upload.id"), index=True)
    job_id: Mapped[str] = mapped_column(ForeignKey("delivery_service_job.id"), unique=True)
    parser_version: Mapped[str] = mapped_column(String(60))
    parser_sha256: Mapped[str] = mapped_column(String(64))
    source_sha256: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict] = mapped_column(JSON)
    sha256: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


    publication_id: Mapped[str | None] = mapped_column(String(32), unique=True)
    publication_version_id: Mapped[str | None] = mapped_column(ForeignKey("product_version.id"), unique=True)
    publication_actor: Mapped[str | None] = mapped_column(String(100))
    publication_warnings: Mapped[list | None] = mapped_column(JSON(none_as_null=True))
    publication_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RetrievalIndex(Base):
    __tablename__ = "retrieval_index"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("project.id"), index=True)
    version_id: Mapped[str] = mapped_column(ForeignKey("product_version.id"), index=True)
    specification: Mapped[dict] = mapped_column(JSON)
    specification_sha256: Mapped[str] = mapped_column(String(64))
    total_chunks: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(24), default="building")
    manifest_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class RetrievalChunk(Base):
    __tablename__ = "retrieval_chunk"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    index_id: Mapped[str] = mapped_column(ForeignKey("retrieval_index.id"), index=True)
    ordinal: Mapped[int] = mapped_column(Integer)
    payload: Mapped[dict] = mapped_column(JSON)
    sha256: Mapped[str] = mapped_column(String(64))
    embedding: Mapped[list] = mapped_column(JSON)
    embedding_sha256: Mapped[str] = mapped_column(String(64))
    __table_args__ = (UniqueConstraint("index_id", "ordinal"),)


class RetrievalHead(Base):
    __tablename__ = "retrieval_head"
    version_id: Mapped[str] = mapped_column(ForeignKey("product_version.id"), primary_key=True)
    index_id: Mapped[str] = mapped_column(ForeignKey("retrieval_index.id"), unique=True)
    revision: Mapped[int] = mapped_column(Integer)


class RetrievalQuery(Base):
    __tablename__ = "retrieval_query"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("project.id"), index=True)
    payload: Mapped[dict] = mapped_column(JSON)
    sha256: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
