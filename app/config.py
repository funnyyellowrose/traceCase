"""Settings loaded from environment / .env."""

from __future__ import annotations

from functools import lru_cache
import json
import os
from pathlib import Path
from typing import Annotated, Literal

from pydantic import AliasChoices, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    app_env: Literal["development", "production"] = "development"
    local_review_only: bool = False
    local_workflow_only: bool = False
    enable_delivery_workflow: bool = False
    delivery_context_chars: int = Field(default=32000, ge=2000, le=1000000)
    delivery_recycle_days: int = Field(default=7, ge=1, le=3650)
    enable_delivery_queue: bool = False
    delivery_redis_url: str = Field(default="", repr=False)
    delivery_broker_url: str = Field(default="", repr=False)
    delivery_queue_capacity: int = Field(default=4, ge=1, le=10000)
    delivery_project_capacity: int = Field(default=2, ge=1, le=10000)
    delivery_browser_capacity: int = Field(default=2, ge=1, le=10000)
    delivery_backlog_limit: int = Field(default=500, ge=1, le=100000)
    delivery_operations_workspace: str = ""
    delivery_redelivery_s: float = Field(default=15, ge=1, le=3600)
    delivery_lease_s: int = Field(default=30, ge=5, le=300)
    delivery_queue_fixture_enabled: bool = False
    delivery_material_max_bytes: int = Field(default=4 * 1024 * 1024, ge=1024, le=16 * 1024 * 1024)
    delivery_material_timeout_s: int = Field(default=30, ge=5, le=120)
    delivery_vector_search: bool = True
    delivery_embedding_cache: str = "./.cache/knowledge"
    delivery_index_timeout_s: int = Field(default=300, ge=30, le=1800)
    delivery_embedding_timeout_s: int = Field(default=30, ge=5, le=120)
    delivery_retrieval_max_chunks: int = Field(default=4096, ge=64, le=50000)
    delivery_generation_enabled: bool = False
    delivery_execution_enabled: bool = False
    delivery_agent_runtime: str = "pi"
    delivery_decision_mode: str = "pi_only"
    delivery_jev_api_key: str = Field(default="", repr=False, exclude=True)
    delivery_jev_model: str = "jev-latest"
    delivery_defect_mutations_enabled: bool = True
    delivery_retest_enabled: bool = True
    delivery_regression_mutations_enabled: bool = True
    delivery_generation_output_tokens: int = Field(default=4000, ge=500, le=16000)
    delivery_model_timeout_s: int = Field(default=120, ge=5, le=600)
    cors_allowed_origins: list[str] = Field(default_factory=list)

    database_url: str = Field(default="sqlite+aiosqlite:///./tracecase.db", repr=False)

    gateway_base_url: str = "https://api.openai.com/v1"
    gateway_api_key: str = Field(default="", repr=False)
    gateway_model: str = "gpt-4o"  # shared default; the judge always uses this
    agent_model: str = ""  # browser-use agent model; empty falls back to gateway_model
    gateway_verify_ssl: bool = True
    gateway_max_tokens: int = 16000  # completion cap for the browser agent's structured output
    enable_llm_probe: bool = True
    enable_llm_budget: bool = True
    enable_diagnostics: bool = True
    enable_execution_attempts: bool = True
    enable_browser_quota: bool = False
    enable_capacity_management: bool = False
    enable_execution_process: bool = False
    enable_fair_scheduler: bool = False
    enable_account_leases: bool = False
    enable_model_quota: bool = False
    enable_reliable_submission: bool = False
    enable_worker_recovery: bool = False
    enable_cancel_propagation: bool = False
    enable_execution_metrics: bool = False
    enable_knowledge: bool = True
    enable_requirement_drafts: bool = False
    enable_memory: bool = True
    enable_fault_analysis: bool = True
    enable_parallel_review: bool = True
    knowledge_model_cache: str = "./.cache/knowledge"
    knowledge_model_download: bool = False
    knowledge_reranker_dir: str = ""
    knowledge_reranker_python: str = "python"
    knowledge_reranker_device: Literal["cpu", "cuda"] = "cpu"
    knowledge_index_timeout_s: float = Field(default=180, ge=30, le=600)
    browser_network_mode: Literal["enforce", "development"] = "enforce"
    telemetry_write_timeout_s: float = Field(default=.5, ge=.05, le=5)
    telemetry_max_spans: int = Field(default=256, ge=8, le=1000)
    # Exact endpoint-hash:model keys; prices per million input/output tokens.
    telemetry_model_prices: dict[str, dict] = Field(default_factory=dict)
    cancel_poll_s: float = Field(default=.5, ge=.1, le=5)
    cancel_cleanup_s: float = Field(default=10, ge=.2, le=120)
    cancel_owner_ttl_s: float = Field(default=30, ge=3, le=600)
    recovery_heartbeat_s: float = Field(default=3, ge=.2, le=60)
    recovery_ttl_s: float = Field(default=20, ge=2, le=600)
    recovery_scan_s: float = Field(default=2, ge=.2, le=60)
    recovery_cleanup_s: float = Field(default=5, ge=.2, le=60)
    outbox_local_capacity: int = Field(default=2, ge=1, le=64)
    outbox_publish_lease_s: float = Field(default=15, ge=5, le=300)
    outbox_redelivery_s: float = Field(default=30, ge=5, le=3600)
    outbox_publish_timeout_s: float = Field(default=5, gt=0, le=30)
    outbox_retry_max_s: float = Field(default=30, ge=1, le=300)
    outbox_lock_path: str = "/tmp/tracecase-outbox-local.lock"
    model_quota_capacity: int = Field(default=2, ge=1, le=64)
    model_quota_limits: dict[str, Annotated[int, Field(ge=1, le=64)]] = Field(default_factory=dict)
    model_quota_wait_s: float = Field(default=15, gt=0, le=3600)
    model_quota_ttl_s: float = Field(default=30, ge=10, le=300)
    model_quota_heartbeat_s: float = Field(default=5, ge=0.2, le=30)
    model_quota_request_timeout_s: float = Field(default=120, gt=0, le=600)
    model_quota_cleanup_s: float = Field(default=5, gt=0, le=60)
    account_lease_ttl_s: float = Field(default=30, ge=10, le=300)
    account_heartbeat_s: float = Field(default=5, ge=0.2, le=30)
    account_wait_s: float = Field(default=120, gt=0, le=3600)
    scheduler_capacity: int = Field(default=2, ge=1, le=64)
    scheduler_project_capacity: int = Field(default=1, ge=1, le=64)
    scheduler_queue_limit: int = Field(default=200, ge=1, le=10000)
    scheduler_project_queue_limit: int = Field(default=100, ge=1, le=10000)
    scheduler_queue_timeout_s: float = Field(default=600, gt=0, le=86400)
    scheduler_lock_path: str = "/tmp/tracecase-fair-scheduler.lock"
    browser_lease_ttl_s: float = Field(default=30, ge=10, le=300)
    browser_heartbeat_s: float = Field(default=5, ge=0.2, le=30)
    browser_quota_wait_s: float = Field(default=120, gt=0, le=3600)
    browser_cleanup_timeout_s: float = Field(default=15, gt=0, le=60)
    llm_request_timeout_s: float = Field(default=30, gt=0, le=300)
    llm_total_timeout_s: float = Field(default=60, gt=0, le=600)
    llm_max_attempts: int = Field(default=3, ge=1, le=5)  # includes the first request
    llm_retry_backoff_s: float = Field(default=0.5, ge=0, le=30)
    llm_retry_max_backoff_s: float = Field(default=5, ge=0, le=60)
    report_language: str = "Chinese (简体中文)"  # language for agent reasoning + judge reason

    # --- optional integrations (both OFF by default — a plain install needs neither) ---
    # Flip via ENABLE_GITLAB / ENABLE_FEISHU. Off hides the UI and 404s the endpoints.
    enable_gitlab: bool = False  # two-way GitLab issue sync
    enable_feishu: bool = False  # Feishu (Lark) bot + Bitable mirror

    # Fernet key encrypting stored test credentials at rest (empty => credential API disabled)
    secret_key: str = Field(default="", repr=False,
                            validation_alias=AliasChoices("TRACECASE_SECRET_KEY", "TESTPILOT_SECRET_KEY"))

    # Empty S3_ENDPOINT => store artifacts on local disk under ./artifacts
    s3_endpoint: str = ""
    s3_access_key: str = ""
    s3_secret_key: str = Field(default="", repr=False)
    s3_bucket: str = "tracecase"
    s3_region: str = "us-east-1"
    artifact_signed_url_ttl_s: int = Field(default=60, ge=1, le=300)

    default_concurrency: int = 2  # per-run worker count (in-process fallback only)
    # Shared browser ceiling when ENABLE_BROWSER_QUOTA is enabled. All workers must
    # share the database and capacity. Disabled: legacy per-process/worker controls.
    max_global_concurrency: int = 16
    case_max_steps: int = 30
    case_timeout_s: int = (
        60  # hard wall-clock cap per case (login + task); per-project override wins
    )
    case_retries: int = (
        0  # no auto-retry — a stuck case fails fast instead of burning 2x the timeout
    )
    # How long the app under test keeps a session alive. A captured login is re-used until
    # this runs out, then re-captured once (single-flight) for everyone. Most systems sit
    # around 30 minutes, so stay just under it.
    session_ttl_min: int = 25

    artifact_dir: str = "./artifacts"

    # Built frontend (web/dist) served by the API as an SPA. Empty => API only
    # (dev uses the Vite server). The Docker image sets this to /app/web_dist.
    web_dist: str = ""

    # GitLab two-way issue sync (Celery worker + beat). Empty redis_url => sync disabled.
    redis_url: str = Field(default="", repr=False)
    task_broker_url: str = Field(default="", repr=False)
    task_result_redis_url: str = Field(default="", repr=False)
    account_lease_redis_url: str = Field(default="", repr=False)
    gitlab_base_url: str = "https://gitlab.com/api/v4"
    gitlab_verify_ssl: bool = True
    gitlab_poll_interval_s: int = 60
    # Server-wide GitLab token (api scope). When set, projects need only pick a
    # GitLab project — no per-project token. A per-project token still overrides it.
    gitlab_token: str = Field(default="", repr=False)

    # --- auth / users ---
    # auth_enabled stays False until the login UI ships, so the app keeps working
    # no-login during the rollout; flip it on to require login + enforce RBAC.
    auth_enabled: bool = False
    # Per-project RBAC by default: a user sees only projects an admin assigned them to
    # (ProjectMember owner/editor/viewer); admins see all. Set True for a shared workspace
    # where any logged-in user has full access to every project (login gate only).
    shared_workspace: bool = False
    jwt_secret: str = Field(default="", repr=False)
    jwt_ttl_hours: int = 24 * 7
    admin_email: str = ""  # seeds the first admin on startup (with admin_password)
    admin_password: str = Field(default="", repr=False)
    # Canonical public URL (domain). Drives BOTH email links (invites/notifications)
    # and the address shown in the UI. Set via PUBLIC_BASE_URL, e.g. http://tracecase.example.com
    public_base_url: str = ""

    # --- Feishu (Lark) feedback bot ---
    # Self-built app credentials (飞书开放平台 自建应用). Empty => webhook disabled.
    feishu_app_id: str = ""
    feishu_app_secret: str = Field(default="", repr=False)
    # Event subscription Verification Token. When set, incoming events must match.
    feishu_verification_token: str = Field(default="", repr=False)
    # Open API base. Cloud 飞书: https://open.feishu.cn ; Lark 国际版: https://open.larksuite.com
    feishu_api_base: str = "https://open.feishu.cn"
    # Also answer questions detected from context (not just @-mentions / p2p).
    feishu_auto_answer_detected: bool = True
    # Ambient monitoring cost gate: non-@ messages need a problem keyword to be
    # processed. Set False to LLM-classify EVERY non-@ message (never drop, higher cost).
    feishu_ambient_require_keyword: bool = True

    # --- system SMTP (invite emails / notifications) ---
    email_from: str = "noreply@example.com"
    email_host: str = "smtp.example.com"
    email_port: int = 25
    email_host_user: str = ""
    email_host_password: str = Field(default="", repr=False)
    email_use_ssl: bool = False
    email_use_tls: bool = False

    @property
    def task_broker(self):
        return self.task_broker_url or self.redis_url

    @property
    def delivery_broker(self):
        return self.delivery_broker_url or self.delivery_redis_url

    @property
    def account_lease_store(self):
        return self.account_lease_redis_url or self.redis_url

    @model_validator(mode="after")
    def production_configuration(self):
        from app.deployment import validate_configuration

        validate_configuration(self)
        if self.enable_delivery_workflow and not self.local_workflow_only:
            raise ValueError("DELIVERY_FOUNDATION_REQUIRES_LOCAL_WORKFLOW_MODE")
        from app.queue_transport import check_amqp_url
        for url in (self.task_broker_url, self.delivery_broker_url):
            if url:
                check_amqp_url(url, production=self.app_env == "production")
        if self.task_broker_url and not ((self.task_result_redis_url or self.redis_url) and self.account_lease_store):
            raise ValueError("LEGACY_BATCH_REQUIRES_RESULT_BACKEND_AND_ACCOUNT_LEASE_STORE")
        if self.enable_delivery_queue and (not self.enable_delivery_workflow or not self.delivery_broker):
            raise ValueError("DELIVERY_QUEUE_REQUIRES_WORKFLOW_AND_BROKER")
        if self.local_workflow_only and (self.local_review_only or not self.enable_delivery_workflow
                                        or self.app_env != "development"):
            raise ValueError("LOCAL_WORKFLOW_MODE_CONFIGURATION_INVALID")
        return self


@lru_cache
def get_settings() -> Settings:
    profile = os.environ.get("TRACECASE_SETTINGS_FILE") or os.environ.get("TESTPILOT_SETTINGS_FILE")
    if profile:
        path = Path(profile)
        if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
            raise ValueError("SETTINGS_FILE_MUST_BE_PRIVATE_REGULAR_FILE")
        try:
            values = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            raise ValueError("SETTINGS_FILE_INVALID") from None
        if not isinstance(values, dict):
            raise ValueError("SETTINGS_FILE_INVALID")
        return Settings(_env_file=None, **values)
    return Settings()
