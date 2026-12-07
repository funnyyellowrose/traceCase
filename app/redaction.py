"""B14: execution-local secret handling and output sanitization."""
from __future__ import annotations

import json
import logging
import re
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import quote, quote_plus, urlsplit

MASK = "[REDACTED]"
_secrets: ContextVar[tuple[str, ...]] = ContextVar("redaction_secrets", default=())
_KEY = re.compile(r"(?i)^(?:password|passwd|(?:client[_-]?)?secret|api[_-]?key|access[_-]?token|refresh[_-]?token|token|authorization|cookie|set-cookie|login_state|sessionStorage|localStorage|x-amz-(?:signature|credential|security-token))$")


def credential_mapping(url, username, password, state=None):
    values = {"tp_username": username or "", "tp_password": password or ""}
    values.update({f"tp_session_{index}": value
                   for index, value in enumerate(session_secrets(state)[1:])})
    if not username and not password and not state:
        return {}
    parts = urlsplit(url or "")
    if (parts.scheme not in ("http", "https") or not parts.hostname
            or parts.username or parts.password or any(c in parts.hostname for c in "*%\\")):
        raise ValueError("B14 credentials require an explicit HTTP(S) start URL")
    # browser-use checks this pattern against the current page before substitution.
    return {f"{parts.scheme}://{parts.netloc}": values}


def redact(value, secrets=()):
    if isinstance(value, dict):
        return {key: MASK if _KEY.fullmatch(str(key)) else redact(item, secrets)
                for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(item, secrets) for item in value]
    if not isinstance(value, str):
        return value
    variants = set()
    for secret in (*_secrets.get(), *secrets):
        if isinstance(secret, str) and secret:
            variants.update((secret, quote(secret, safe=""), quote_plus(secret),
                             json.dumps(secret, ensure_ascii=True)[1:-1]))
    for secret in sorted(variants, key=len, reverse=True):
        value = value.replace(secret, MASK)
    value = re.sub(r"sk-[A-Za-z0-9_-]{8,}", MASK, value)
    value = re.sub(r"(?i)((?:Bearer|Basic)\s+)[A-Za-z0-9._~+/=-]+", r"\1" + MASK, value)
    value = re.sub(r"(?im)((?:set-cookie|cookie)\s*:\s*)[^\r\n]+", r"\1" + MASK, value)
    value = re.sub(r"(?i)((?:x-amz-signature|x-amz-credential|x-amz-security-token)=)[^&\s]+",
                   r"\1" + MASK, value)
    value = re.sub(r'''(?ix)((?:password|passwd|api[_-]?key|(?:access_|refresh_)?token|secret|密码)\s*["']?\s*[:=：]\s*)(?:"[^"]*"|'[^']*'|[^\s,;&]+)''',
                   lambda match: match[1] + MASK, value)
    return value


def session_secrets(state):
    """Extract individual values, not just the serialized session bundle."""
    if not state:
        return ()
    found = [state]
    try:
        def visit(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    if (key == "value" or _KEY.fullmatch(str(key))) and isinstance(item, str) and item:
                        found.append(item)
                        try:
                            visit(json.loads(item))
                        except (TypeError, ValueError):
                            pass
                    else:
                        visit(item)
            elif isinstance(value, list):
                for item in value:
                    visit(item)
        visit(json.loads(state))
    except (TypeError, ValueError):
        pass
    return tuple(found)


@contextmanager
def secret_scope(*values):
    token = _secrets.set((*_secrets.get(), *(v for v in values if v)))
    try:
        yield
    finally:
        _secrets.reset(token)


def install_log_redaction():
    """Sanitize before handlers, including traceback text and third-party loggers."""
    previous = logging.getLogRecordFactory()
    if getattr(previous, "_b14", False):
        return

    def factory(*args, **kwargs):
        record = previous(*args, **kwargs)
        if record.name == "uvicorn.access" and isinstance(record.args, tuple) and len(record.args) == 5:
            # Uvicorn's access formatter unpacks this protocol tuple before formatting.
            record.msg = redact(str(record.msg))
            record.args = tuple(redact(item) for item in record.args)
        else:
            record.msg, record.args = redact(record.getMessage()), ()
        if record.exc_info:
            record.exc_text = redact(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        return record

    factory._b14 = True
    logging.setLogRecordFactory(factory)
