"""LLM clients (OpenAI-compatible gateway).

Base URL / API key / models resolve from admin-managed AppSetting overrides
(System settings → LLM model) with the env values as fallback, so the platform's
underlying model can be changed at runtime without a redeploy. Overrides are
cached per process for a short TTL; workers pick up changes on their next case.
"""

from __future__ import annotations

import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from urllib.parse import urlparse

import httpx
from openai import AsyncOpenAI

from app.config import get_settings
from app.llm_budget import BudgetTransport, ModelBudget, execution_budget

# AppSetting keys (written by PUT /admin/settings/llm)
LLM_BASE_URL_KEY = "llm_base_url"
LLM_API_KEY_KEY = "llm_api_key"  # stored encrypted
LLM_MODEL_KEY = "llm_model"
LLM_AGENT_MODEL_KEY = "llm_agent_model"
_KEYS = (LLM_BASE_URL_KEY, LLM_API_KEY_KEY, LLM_MODEL_KEY, LLM_AGENT_MODEL_KEY)


@dataclass(frozen=True)
class LLMConfig:
    base_url: str
    api_key: str = field(repr=False)
    model: str  # judge + default agent model
    agent_model: str  # "" => use model


_cached: LLMConfig | None = None
_cached_at: float = 0.0
_TTL_S = 30.0  # ponytail: pull-based refresh; push invalidation across processes if 30s lag hurts
_pinned_config: ContextVar[LLMConfig | None] = ContextVar("attempt_llm_config", default=None)


@contextmanager
def pin_llm_config(config: LLMConfig | None):
    token = _pinned_config.set(config)
    try:
        yield
    finally:
        _pinned_config.reset(token)


def invalidate_llm_cache() -> None:
    """Drop this process's cache (called after an admin update)."""
    global _cached
    _cached = None


async def llm_config() -> LLMConfig:
    """Effective LLM config: AppSetting overrides over env defaults, briefly cached."""
    global _cached, _cached_at
    if (pinned := _pinned_config.get()) is not None:
        return checked_config(pinned)
    if _cached is not None and time.monotonic() - _cached_at < _TTL_S:
        return checked_config(_cached)
    s = get_settings()
    over: dict[str, str | None] = {}
    try:
        from app.db import db_session
        from app.settings_store import get_setting

        async with db_session() as sess:
            for key in _KEYS:
                over[key] = await get_setting(sess, key)
    except Exception:  # DB unavailable (early boot, bare tests) -> env values only
        if s.app_env == "production":
            from app.deployment import DeploymentError

            raise DeploymentError("MODEL_SETTINGS_UNREADABLE") from None
        over = {}
    _cached = LLMConfig(
        base_url=over.get(LLM_BASE_URL_KEY) or s.gateway_base_url,
        api_key=over.get(LLM_API_KEY_KEY) or s.gateway_api_key,
        model=over.get(LLM_MODEL_KEY) or s.gateway_model,
        agent_model=over.get(LLM_AGENT_MODEL_KEY) or s.agent_model,
    )
    _cached_at = time.monotonic()
    return checked_config(_cached)


def checked_config(config: LLMConfig) -> LLMConfig:
    from app.deployment import validate_model

    validate_model(get_settings(), config.base_url, config.api_key, config.model)
    return config


def _http_client(budget: ModelBudget | None, phase: str, legacy_timeout: int, base_url=None):
    s = get_settings()
    if budget is None and not s.enable_model_quota and not s.enable_cancel_propagation and not s.enable_execution_metrics:
        return httpx.AsyncClient(verify=s.gateway_verify_ssl, timeout=legacy_timeout)
    transport = httpx.AsyncHTTPTransport(verify=s.gateway_verify_ssl, retries=0)
    if s.enable_execution_metrics:
        from app.telemetry import MetricsTransport

        transport = MetricsTransport(transport, base_url or s.gateway_base_url, phase)
    if s.enable_cancel_propagation:
        from app.cancellation import CancelTransport

        transport = CancelTransport(transport)
    if s.enable_model_quota:
        from app.model_quota import QuotaTransport

        transport = QuotaTransport(transport, base_url or s.gateway_base_url,
                                   request_timeout_s=legacy_timeout)
    if budget is not None:
        transport = BudgetTransport(transport, budget, phase)
    client = httpx.AsyncClient(transport=transport,
                              timeout=budget.request_timeout_s if budget else legacy_timeout)
    from app.cancellation import current

    if (scope := current.get()) is not None:
        scope.clients.append(client)
    return client


async def openai_client(budget: ModelBudget | None = None, *, phase="judge") -> AsyncOpenAI:
    """Async OpenAI client for the judge. verify=False tolerates a self-signed gateway cert."""
    cfg = await llm_config()
    budget = budget if budget is not None else execution_budget()
    http = _http_client(budget, phase, 60, cfg.base_url)
    return AsyncOpenAI(
        base_url=cfg.base_url, api_key=cfg.api_key, http_client=http,
        **({"max_retries": 0} if budget is not None or get_settings().enable_model_quota else {}),
    )


async def browser_use_llm(budget: ModelBudget | None = None, *, phase="agent"):
    """LLM handed to the browser-use Agent. Imported lazily so `app.engine` stays import-safe."""
    from browser_use import ChatOpenAI

    s = get_settings()
    cfg = await llm_config()
    # browser-use's ChatOpenAI passes http_client straight to AsyncOpenAI; use it to
    # tolerate the gateway's self-signed cert (verify=False), same as the judge client.
    budget = budget if budget is not None else execution_budget()
    http = _http_client(budget, phase, 120, cfg.base_url)
    return ChatOpenAI(
        # browser-use agent can run a different (e.g. local VLM) model than the judge;
        # falls back to the shared model when no agent model is set.
        model=cfg.agent_model or cfg.model,
        base_url=cfg.base_url,
        api_key=cfg.api_key,
        http_client=http,
        # complex pages produce long structured output; the 4096 default truncates it
        # into invalid JSON. raise the ceiling and also put the schema in the system
        # prompt so the model reliably returns the right shape.
        max_completion_tokens=s.gateway_max_tokens,
        add_schema_to_system_prompt=True,
        # DeepSeek rejects response_format=json_schema; browser-use still validates
        # the returned JSON against its Pydantic output model in this mode.
        dont_force_structured_output=urlparse(cfg.base_url).hostname == "api.deepseek.com",
        **({"max_retries": 0} if budget is not None or s.enable_model_quota else {}),
    )
