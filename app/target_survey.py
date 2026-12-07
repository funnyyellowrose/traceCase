"""Installed order-site DOM observation; all business writes remain denied by the parent."""
import base64

from app import product_assets as a
from app.execution_operation import Browser


async def collect(payload, credentials, url, adapter, target):
    a.require(url.rstrip("/") == target["origin"] and target["adapter"] == "order.v3", "TARGET_SURVEY_SCOPE_INVALID", 403)
    build = await adapter.build(target)
    a.require(build.get("build_id") == payload["target_build"] and build.get("data_generation") == target["data_generation"], "TARGET_SURVEY_BUILD_DRIFT")
    facts = await adapter.facts(target, "catalog", payload["namespace"])
    binding = {"namespace": payload["namespace"], "object_id": "catalog", "initial_facts": facts}
    policy = adapter.browser_policy(target, binding, None)
    blocked = []

    async def deny(event, browser):
        a.require(event.get("event") == "write_request", "SURVEY_UNEXPECTED_WRITE_RESULT")
        blocked.append({"path": event["request"]["path"], "method": event["request"]["method"]})
        await browser.send({"allow": False})

    browser = await Browser.start()
    try:
        auth = {"initial_state": "authenticated", "allow_login": True, "allow_session_reuse": False,
            "allow_refresh": False, "expected_transition": "none", "identity_check": "exact configured username and role"}
        observation = await browser.request({"origin": target["origin"], "namespace": payload["namespace"], "policy": policy,
            "credentials": credentials, "authentication": auth, "attempts": {}}, deny)
        identity = observation.get("identity")
        a.require(identity and identity["username"] == credentials["username"] and identity["role"] == payload["target_role"], "SURVEY_IDENTITY_UNCONFIRMED")
        views = [{"view": "orders", **observation}]
        if "create_form" in payload["views"]:
            observation = await browser.request({"tool": "click", "selector": "#create"}, deny)
            a.require(not observation.get("error"), "SURVEY_VIEW_UNAVAILABLE")
            views.append({"view": "create_form", **observation})
        terminal = await browser.request({"tool": "capture", "assertions": []}, deny)
        a.require("screenshot" in terminal, "SURVEY_SCREENSHOT_UNAVAILABLE")
        after = await adapter.facts(target, "catalog", payload["namespace"])
        a.require(a.digest(facts["raw"]["orders"]) == a.digest(after["raw"]["orders"])
            and a.digest(facts["raw"]["products"]) == a.digest(after["raw"]["products"])
            and a.digest(facts["raw"]["customers"]) == a.digest(after["raw"]["customers"]), "SURVEY_BUSINESS_SIDE_EFFECT_DETECTED")
        controls = [{**control, "view": view["view"]} for view in views for control in view["controls"]]
        text = "\n".join(view["text"] for view in views)
        for secret in credentials.values():
            text = text.replace(secret, "[redacted]")
        result = {"url": url, "title": "订单页面观察", "text": text[:16000], "controls": controls,
            "observed_selectors": [{**item, "view": view["view"]} for view in views for item in view.get("observed_selectors", [])],
            "views": [v["view"] for v in views], "identity_verified": True, "blocked_requests": blocked,
            "collector_version": "installed-order-dom-v1", "target_build": payload["target_build"],
            "facts_sha256_before": a.digest({k: facts["raw"][k] for k in ("orders", "products", "customers")}),
            "business_unchanged": True, "observed_at": after["captured_at"], "screenshot": terminal["screenshot"]}
        # Refuse credential leakage, including locator labels and screenshot protocol fields.
        import json
        encoded = json.dumps({k: v for k, v in result.items() if k != "screenshot"}, ensure_ascii=False)
        a.require(all(secret not in encoded for secret in credentials.values()), "SURVEY_CREDENTIAL_REDACTION_FAILED")
        a.require(base64.b64decode(result["screenshot"]).startswith(b"\x89PNG"), "SURVEY_SCREENSHOT_INVALID")
        return result
    finally:
        await browser.close()
