"""C05 policy decisions contain capabilities and reason codes, never credentials."""
from app.redaction import redact, secret_scope, session_secrets


def modes(spec):
    reasons = []
    if spec.login_state:
        reasons.append("session_state_present")
    if spec.login_username or spec.login_password:
        reasons.append("login_credentials_present")
    with secret_scope(spec.login_username, spec.login_password, *session_secrets(spec.login_state)):
        if redact(spec.prompt) != spec.prompt:
            reasons.append("sensitive_prompt_detected")
        inputs = {"expected": spec.expected, "start_url": spec.start_url, "assertions": spec.assertions}
        if redact(inputs) != inputs:
            reasons.append("sensitive_input_detected")
    protected = bool(reasons)
    return {"schema_version": "c05.1", "privacy_mode": "protected" if protected else "standard",
            "evidence_mode": "redacted_text" if protected else "dom_and_media",
            "capabilities": {"screenshots": not protected, "video": not protected,
                             "vision": not protected, "terminal_dom": not protected, "browser_trace": False},
            "reasons": reasons, "browser_trace_reason": "raw_browser_trace_disabled",
            "text_to_model": True, "sensitive_scope": "configured_credentials_session_values_and_recognized_patterns"}


def present(value):
    if value is not None:
        return value
    return {"schema_version": "c05.1", "privacy_mode": "unknown", "evidence_mode": "unknown",
            "capabilities": {name: None for name in ("screenshots", "video", "vision", "terminal_dom", "browser_trace")},
            "reasons": ["historical_mode_not_recorded"], "text_to_model": None}
