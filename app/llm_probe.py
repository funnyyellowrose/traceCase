"""Read-only capability probes. No browser, settings writes or provider error echoes."""

from __future__ import annotations

import asyncio
import base64
import json
import secrets
import struct
import time
import zlib
from urllib.parse import urlparse

import httpx

from app.llm import LLMConfig
from app.schemas import LlmProbeIn


def candidate_config(body: LlmProbeIn, saved: LLMConfig) -> LLMConfig:
    base = (body.base_url if body.base_url is not None else saved.base_url).strip().rstrip("/")
    url = urlparse(base)
    if (url.scheme not in ("http", "https") or not url.hostname
            or url.username or url.password or url.query or url.fragment):
        raise ValueError("Invalid endpoint URL")
    try:
        url.port
    except ValueError:
        raise ValueError("Invalid endpoint URL") from None
    key = (body.api_key or "").strip()
    if not key and base != saved.base_url.strip().rstrip("/"):
        raise ValueError("Enter a key for the changed endpoint")
    model = (body.model if body.model is not None else saved.model).strip()
    agent = (body.agent_model if body.agent_model is not None else saved.agent_model).strip()
    if not model:
        raise ValueError("Enter a model")
    return LLMConfig(base, key or saved.api_key, model, agent)


def _image() -> str:
    # Two solid blocks, encoded with stdlib so the probe needs no browser/Pillow.
    def chunk(kind, data):
        return struct.pack("!I", len(data)) + kind + data + struct.pack(
            "!I", zlib.crc32(kind + data) & 0xFFFFFFFF
        )

    row = b"\x00" + b"\xff\x00\x00" * 32 + b"\x00\x00\xff" * 32
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack("!2I5B", 64, 32, 8, 2, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(row * 32)) + chunk(b"IEND", b"")
    return "data:image/png;base64," + base64.b64encode(png).decode()


def _failure(status: int, payload: object) -> str:
    if status in (401, 403):
        return "authentication"
    if status == 429:
        return "rate_limited"
    if status >= 500:
        return "provider_error"
    # Classify known provider hints, but never return their raw message (may contain secrets).
    hint = json.dumps(payload).lower()
    if any(s in hint for s in ("model_not_found", "model not found", "model is not supported",
                               "model does not exist", "invalid model")):
        return "model_unavailable"
    if status in (404, 405):
        return "endpoint_unavailable"
    if status in (400, 415, 422):
        return "incompatible_request"
    return "http_error"


async def _check(client, cfg, model, kind, mode, timeout_s):
    started = time.monotonic()
    result = {"kind": kind, "mode": mode, "status": "failed", "code": "invalid_response",
              "http_status": None, "elapsed_ms": 0}
    token = secrets.token_hex(8)
    expected = {"token": token}
    schema = {"type": "object", "properties": {"token": {"type": "string"}},
              "required": ["token"], "additionalProperties": False}
    content = f'Return only this JSON object, with no markdown: {{"token":"{token}"}}'
    request = {"model": model, "messages": [{"role": "system", "content": "Return JSON only."},
                                              {"role": "user", "content": content}]}
    if kind == "text":
        request["messages"][1]["content"] = f"Reply with exactly {token}, nothing else."
        request["messages"][0]["content"] = "Follow the user's output format exactly."
    elif kind == "vision":
        expected = {"left": "red", "right": "blue"}
        request["messages"][1]["content"] = [
            {"type": "text", "text": 'Identify the color of each of the two blocks in the image. '
             'Return JSON only with keys "left" and "right", each a lowercase English color name.'},
            {"type": "image_url", "image_url": {"url": _image()}},
        ]
    elif mode == "json_schema":
        request["response_format"] = {"type": "json_schema", "json_schema": {
            "name": "capability_probe", "strict": True, "schema": schema,
        }}
    elif mode == "json_object":
        request["response_format"] = {"type": "json_object"}
    else:
        request["messages"][0]["content"] += "\n<json_schema>" + json.dumps(schema) + "</json_schema>"
    try:
        async with asyncio.timeout(timeout_s):
            response = await client.post(
                cfg.base_url + "/chat/completions",
                headers={"Authorization": "Bearer " + cfg.api_key}, json=request,
            )
            result["http_status"] = response.status_code
            try:
                data = response.json()
            except ValueError:
                data = None
            if not response.is_success:
                result["code"] = _failure(response.status_code, data)
                return result
            try:
                answer = data["choices"][0]["message"]["content"]
                valid = answer.strip() == token if kind == "text" else json.loads(answer) == expected
            except (TypeError, KeyError, IndexError, ValueError, AttributeError):
                result["code"] = "invalid_response"
                return result
            if valid:
                result.update(status="passed", code="ok")
            else:
                result["code"] = "observation_mismatch" if kind == "vision" else "invalid_response"
    except (TimeoutError, httpx.TimeoutException):
        result["code"] = "timeout"
    except httpx.RequestError:
        result["code"] = "network_error"
    except Exception as exc:
        from app.model_quota import ModelQuotaError

        if not isinstance(exc, ModelQuotaError):
            raise
        result["code"] = str(exc)
    finally:
        result["elapsed_ms"] = int((time.monotonic() - started) * 1000)
    return result


async def probe(cfg: LLMConfig, *, check_vision=False, timeout_s=15, transport=None) -> dict:
    from app.config import get_settings

    roles = {}
    for role, model in (("judge", cfg.model), ("agent", cfg.agent_model or cfg.model)):
        roles.setdefault(model, []).append(role)
    started = time.monotonic()
    if get_settings().enable_model_quota:
        from app.model_quota import QuotaTransport

        transport = QuotaTransport(transport or httpx.AsyncHTTPTransport(
            verify=get_settings().gateway_verify_ssl), cfg.base_url, request_timeout_s=timeout_s)
    async with httpx.AsyncClient(
        timeout=timeout_s, verify=get_settings().gateway_verify_ssl,
        follow_redirects=False, transport=transport,
    ) as client:
        async def model_checks(model, model_roles):
            agent_mode = "prompt_json" if urlparse(cfg.base_url).hostname == "api.deepseek.com" else "json_schema"
            modes = []
            if "judge" in model_roles:
                modes.append("json_object")
            if "agent" in model_roles:
                modes.append(agent_mode)
            checks = [await _check(client, cfg, model, "text", "text", timeout_s)]
            if checks[0]["status"] == "passed":
                checks += await asyncio.gather(*(
                    _check(client, cfg, model, "structured", mode, timeout_s) for mode in modes
                ), *([_check(client, cfg, model, "vision", "image", timeout_s)] if check_vision else []))
            else:
                checks += [{"kind": "structured", "mode": mode, "status": "skipped",
                            "code": "text_failed", "http_status": None, "elapsed_ms": 0}
                           for mode in modes]
            if not check_vision or checks[0]["status"] != "passed":
                checks.append({"kind": "vision", "mode": "image", "status": "skipped",
                               "code": "not_requested" if not check_vision else "text_failed",
                               "http_status": None, "elapsed_ms": 0})
            text_ready = all(c["status"] == "passed" for c in checks if c["kind"] != "vision")
            return {"model": model, "roles": model_roles, "text_ready": text_ready, "checks": checks}

        models = await asyncio.gather(*(model_checks(m, rs) for m, rs in roles.items()))
    return {"models": models, "text_ready": all(m["text_ready"] for m in models),
            "elapsed_ms": int((time.monotonic() - started) * 1000)}
