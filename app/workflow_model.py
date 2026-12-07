"""One bounded provider request per durable reservation; no hidden SDK retry loop."""
import asyncio
from datetime import UTC, datetime
import json
import uuid

from sqlalchemy import update

from app.db import db_session
from app.models import WorkflowModelCall
from app.product_assets import DeliveryError, digest, identity, require


async def record_response(session, call_id, owner, payload):
    """Write once, independently of stage ownership and budget settlement."""
    result = await session.execute(update(WorkflowModelCall).where(
        WorkflowModelCall.id == call_id, WorkflowModelCall.owner == owner,
        WorkflowModelCall.state == "reserved", WorkflowModelCall.response_id.is_(None),
    ).values(response_id=identity(), response_payload=payload, response_sha256=digest(payload),
             response_created_at=datetime.now(UTC)))
    if result.rowcount != 1:
        call = await session.get(WorkflowModelCall, call_id, populate_existing=True)
        require(call is not None and call.owner == owner and call.state == "reserved",
                "MODEL_CALL_OWNERSHIP_LOST")
        require(False, "MODEL_RESPONSE_ALREADY_RECORDED")


async def complete(pid, sid, owner, *, max_output_tokens=1000, provider=None, generation_input=None):
    from app import workflow_context as context, workflow_budget as budget, workflows as w

    require(type(max_output_tokens) is int and 1 <= max_output_tokens <= 100000, "MODEL_OUTPUT_LIMIT_INVALID", 422)
    async with db_session(fenced=False) as session:
        task, flow = await w.stage(session, pid, sid)
        w.owned(task, owner)
        frozen = await context.build(session, pid, sid, generation_input=generation_input)
        outgoing = context.messages(frozen)
        # UTF-8 bytes conservatively bound BPE input tokens; include protocol overhead.
        input_bound = len(json.dumps(outgoing, ensure_ascii=False).encode()) + 1024
        allowance = input_bound + max_output_tokens
        call = await budget.reserve(session, pid, sid, owner, request_key=uuid.uuid4().hex,
                                    allowance=allowance, context_id=frozen.id)
        deadline = min(budget.Limits.model_validate(b.limits).deadline for b in await budget.scopes(session, flow, task))
        from app.config import get_settings
        timeout = min(get_settings().delivery_model_timeout_s, (deadline - datetime.now(UTC)).total_seconds(),
                      (w.utc(task.lease_expires_at) - datetime.now(UTC)).total_seconds())
    require(timeout > 0, "MODEL_REQUEST_DEADLINE_EXCEEDED")
    try:
        async with asyncio.timeout(timeout):
            result = await (provider or request)(outgoing, frozen.payload["model"], max_output_tokens, timeout)
        used = result.get("total_tokens")
    except BaseException as exc:
        # The provider may have processed the request; preserve the full charge.
        try:
            async with db_session(fenced=False) as session:
                await budget.settle(session, pid, call.id, owner, None)
        except DeliveryError:
            pass  # Lost ownership leaves the full durable reservation charged.
        import httpx
        from openai import APIConnectionError, APIStatusError, APITimeoutError
        if isinstance(exc, (httpx.TimeoutException, APITimeoutError)):
            raise DeliveryError("MODEL_REQUEST_TIMEOUT_OUTCOME_UNKNOWN") from None
        if isinstance(exc, (APIConnectionError, httpx.TransportError)):
            raise DeliveryError("MODEL_PROVIDER_CONNECTION_OUTCOME_UNKNOWN") from None
        if isinstance(exc, APIStatusError):
            code = {401: "MODEL_PROVIDER_AUTHENTICATION_REJECTED", 403: "MODEL_PROVIDER_ACCESS_REJECTED",
                429: "MODEL_PROVIDER_RATE_LIMITED"}.get(exc.status_code, "MODEL_PROVIDER_RESPONSE_FAILED")
            raise DeliveryError(code) from None
        raise
    async with db_session(fenced=False) as session:
        response = {"content": result.get("content"), "total_tokens": used}
        await record_response(session, call.id, owner, response)
    async with db_session(fenced=False) as session:
        settled = await budget.settle(session, pid, call.id, owner, used)
    require(settled.state == "settled", "MODEL_USAGE_UNKNOWN_OR_EXCEEDS_RESERVATION")
    return result["content"]


async def request(outgoing, identity, max_output_tokens, timeout):
    import httpx
    from openai import AsyncOpenAI
    from app.llm import llm_config
    from app.workflow_context import model_identity
    from app.config import get_settings

    require(await model_identity() == identity, "MODEL_CONFIGURATION_CHANGED")
    config = await llm_config()
    async with AsyncOpenAI(base_url=config.base_url, api_key=config.api_key, max_retries=0,
        http_client=httpx.AsyncClient(verify=get_settings().gateway_verify_ssl, timeout=timeout)) as client:
        response = await client.chat.completions.create(model=config.model, messages=outgoing,
            max_completion_tokens=max_output_tokens)
    return {"content": response.choices[0].message.content,
            "total_tokens": response.usage.total_tokens if response.usage else None}
