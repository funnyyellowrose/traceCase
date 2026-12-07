"""One owner for model retries, with a shared monotonic deadline per execution."""

from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx


class ModelBudgetError(Exception):
    def __init__(self, code: str, *, phase: str, attempts: int, cause: str = "", status=None):
        self.code, self.phase, self.attempts = code, phase, attempts
        self.cause, self.status = cause, status
        detail = f"{code}: phase={phase}, attempts={attempts}"
        if cause:
            detail += f", cause={cause}"
        if status is not None:
            detail += f", HTTP={status}"
        super().__init__(detail)


@dataclass
class ModelBudget:
    deadline: float
    request_timeout_s: float
    max_attempts: int
    backoff_s: float
    max_backoff_s: float
    error: ModelBudgetError | None = None

    @property
    def remaining(self) -> float:
        return max(0.0, self.deadline - time.monotonic())

    def fail(self, code, *, phase, attempts, cause="", status=None):
        if self.error is None:
            self.error = ModelBudgetError(
                code, phase=phase, attempts=attempts, cause=cause, status=status
            )
        return self.error


def execution_budget(total_s: float | None = None) -> ModelBudget | None:
    from app.config import get_settings

    s = get_settings()
    if not s.enable_llm_budget:
        return None
    return ModelBudget(
        deadline=time.monotonic() + (s.llm_total_timeout_s if total_s is None else total_s),
        request_timeout_s=s.llm_request_timeout_s,
        max_attempts=s.llm_max_attempts,
        backoff_s=s.llm_retry_backoff_s,
        max_backoff_s=s.llm_retry_max_backoff_s,
    )


def _retry_after(value: str | None) -> float:
    if not value:
        return 0.0
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=UTC)
            return max(0.0, (date - datetime.now(UTC)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return 0.0


class BudgetTransport(httpx.AsyncBaseTransport):
    """Buffer model responses inside the time limit, including streamed HTTP bodies."""

    def __init__(self, transport, budget: ModelBudget, phase: str):
        self.transport, self.budget, self.phase = transport, budget, phase

    async def aclose(self):
        await self.transport.aclose()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        budget = self.budget
        if budget.error:
            raise budget.error
        body = await request.aread()
        attempts = 0
        while True:
            remaining = budget.remaining
            if remaining <= 0:
                raise budget.fail("llm_total_budget_exhausted", phase=self.phase, attempts=attempts)
            allowance = min(budget.request_timeout_s, remaining)
            deadline_limited = remaining <= budget.request_timeout_s
            attempts += 1
            response = None
            status = None
            retry_after = 0.0
            try:
                async with asyncio.timeout(allowance):
                    outgoing = httpx.Request(
                        request.method, request.url, headers=request.headers,
                        content=body, extensions=request.extensions,
                    )
                    response = await self.transport.handle_async_request(outgoing)
                    await response.aread()
                status = response.status_code
                if status < 400:
                    return response
                retry_after = _retry_after(response.headers.get("retry-after"))
                if status not in (408, 409, 429, 500, 502, 503, 504):
                    code = "llm_authentication_error" if status in (401, 403) else "llm_request_rejected"
                    hint = response.text.lower()
                    image_unsupported = status in (400, 422) and any(s in hint for s in (
                        "does not support image", "does not support vision", "vision is not supported",
                        "image_url is only supported by certain models",
                    ))
                    raise budget.fail(
                        code, phase=self.phase, attempts=attempts, status=status,
                        cause="image_unsupported" if image_unsupported else "",
                    )
                cause = "rate_limited" if status == 429 else "provider_error"
            except (TimeoutError, httpx.TimeoutException):
                if deadline_limited or budget.remaining <= 0:
                    raise budget.fail(
                        "llm_total_budget_exhausted", phase=self.phase, attempts=attempts
                    ) from None
                cause = "request_timeout"
            except httpx.TransportError:
                cause = "network_error"
            finally:
                if response is not None:
                    await response.aclose()
            if attempts >= budget.max_attempts:
                raise budget.fail(
                    "llm_retries_exhausted", phase=self.phase, attempts=attempts,
                    cause=cause, status=status,
                )
            backoff = min(budget.max_backoff_s, budget.backoff_s * 2 ** (attempts - 1))
            delay = max(random.uniform(0, backoff), retry_after)
            if delay >= budget.remaining:
                raise budget.fail(
                    "llm_total_budget_exhausted", phase=self.phase, attempts=attempts,
                    cause="retry_wait_exceeds_remaining_budget", status=status,
                )
            await asyncio.sleep(delay)
