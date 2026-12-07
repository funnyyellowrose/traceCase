"""Isolated non-JS Chromium. The only write permitted is one exact login POST."""
import asyncio
import base64
from datetime import UTC, datetime
import json
import re
from pathlib import Path
import sys


async def capture(body):
    from playwright.async_api import async_playwright
    from urllib.parse import parse_qs
    grant, credentials, url = body["grant"], body["credentials"], body["url"]
    login = grant["login"]
    allowed = set(grant["read_urls"] + ([login["page_url"]] if login else []))
    blocked, login_sent = [], False
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=pw.chromium.executable_path, headless=True,
            args=["--disable-background-networking", "--disable-sync"])
        try:
            context = await browser.new_context(java_script_enabled=False, service_workers="block",
                accept_downloads=False, viewport={"width": 1280, "height": 900})
            await context.route_web_socket("**/*", lambda ws: ws.close())

            async def route(request_route):
                nonlocal login_sent
                request = request_route.request
                if datetime.fromisoformat(grant["expires_at"]) <= datetime.now(UTC):
                    blocked.append({"url": request.url, "method": request.method, "reason": "grant_expired"})
                    await request_route.abort()
                elif request.method == "GET" and request.url in allowed and request.resource_type == "document":
                    response = await request_route.fetch(max_redirects=0, timeout=7000)
                    if 300 <= response.status < 400:
                        blocked.append({"url": request.url, "method": "GET", "reason": "redirect_requires_new_grant"})
                        await request_route.abort()
                    else:
                        await request_route.fulfill(response=response)
                elif (login and credentials and not login_sent and request.method == "POST"
                      and request.url == login["submit_url"] and request.resource_type == "document"):
                    values = parse_qs(request.post_data or "", keep_blank_values=True)
                    if (username_name and password_name and values == {
                            username_name: [credentials["username"]], password_name: [credentials["password"]]}):
                        login_sent = True
                        response = await request_route.fetch(max_redirects=0, timeout=7000)
                        if 300 <= response.status < 400:
                            headers = {k: v for k, v in response.headers.items() if k.lower() not in {"location", "content-length", "content-encoding"}}
                            await request_route.fulfill(status=200, headers=headers, body="")
                        else:
                            await request_route.fulfill(response=response)
                    else:
                        blocked.append({"url": request.url, "method": "POST", "reason": "login_fields_outside_grant"})
                        await request_route.abort()
                else:
                    blocked.append({"url": request.url[:2048], "method": request.method, "resource_type": request.resource_type})
                    await request_route.abort()

            await context.route("**/*", route)
            page = await context.new_page()
            page.set_default_timeout(7000)
            username_name = password_name = None
            if login:
                await page.goto(login["page_url"], wait_until="domcontentloaded")
                username_name = await page.locator(login["username_selector"]).get_attribute("name")
                password_name = await page.locator(login["password_selector"]).get_attribute("name")
                await page.locator(login["username_selector"]).fill(credentials["username"])
                await page.locator(login["password_selector"]).fill(credentials["password"])
                async with page.expect_navigation(wait_until="domcontentloaded"):
                    await page.locator(login["submit_selector"]).click()
                if not login_sent:
                    raise ValueError("SURVEY_LOGIN_UNSUPPORTED")
            await page.goto(url, wait_until="domcontentloaded")
            if page.url != url:
                raise ValueError("SURVEY_REDIRECT_NOT_GRANTED")
            identity = page.locator(grant["identity_selector"])
            if await identity.count() != 1 or (await identity.inner_text()).strip() != grant["identity_text"]:
                raise ValueError("SURVEY_IDENTITY_UNCONFIRMED")
            text = await page.locator("body").inner_text()
            if len(text) > 16000:
                raise ValueError("SURVEY_PAGE_TOO_LARGE")
            controls = []
            locator = page.locator("input, select, textarea, button, a[href]")
            if await locator.count() > 200:
                raise ValueError("SURVEY_PAGE_TOO_LARGE")
            for element in await locator.all():
                element_id = await element.get_attribute("id")
                selector = "#" + element_id if element_id and re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_-]{0,99}", element_id) else None
                if selector and await page.locator(selector).count() != 1:
                    selector = None
                controls.append({"tag": await element.evaluate("e => e.tagName.toLowerCase()"),
                    "selector": selector, "selector_source": "unique_observed_dom_id" if selector else None,
                    "name": await element.get_attribute("name"), "type": await element.get_attribute("type"),
                    "label": (await element.get_attribute("aria-label") or await element.inner_text())[:300],
                    "href": await element.get_attribute("href")})
            # No input values or authentication storage are part of observations.
            if credentials:
                for value in credentials.values():
                    text = text.replace(value, "[redacted]")
            masks = [page.locator("input, textarea")]
            if credentials:
                masks.extend(page.get_by_text(value, exact=False) for value in credentials.values())
            screenshot = await page.screenshot(mask=masks, full_page=False)
            observed_selectors = []
            for element in (await page.locator("[id]").all())[:200]:
                element_id = await element.get_attribute("id")
                if element_id and re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_-]{0,99}", element_id):
                    selector = "#" + element_id
                    if await element.is_visible() and await page.locator(selector).count() == 1:
                        observed_selectors.append({"selector": selector, "selector_source": "unique_observed_dom_id"})
            result = {"url": page.url, "title": await page.title(), "text": text, "controls": controls,
                "observed_selectors": observed_selectors,
                "collector_version": "readonly-dom-v2",
                "identity_verified": True, "blocked_requests": blocked[:100],
                "observed_at": datetime.now(UTC).isoformat(), "screenshot": base64.b64encode(screenshot).decode()}
            if credentials:
                encoded = json.dumps({k: v for k, v in result.items() if k != "screenshot"}, ensure_ascii=False)
                for value in credentials.values():
                    encoded = encoded.replace(value, "[redacted]")
                result = {**json.loads(encoded), "screenshot": result["screenshot"]}
            return result
        finally:
            await browser.close()


def main():
    import ctypes
    import os
    import signal
    if sys.platform == "linux":
        parent = os.getppid()
        ctypes.CDLL(None).prctl(1, signal.SIGKILL)
        if parent != os.getppid():
            raise SystemExit(1)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    try:
        body = json.loads(sys.stdin.buffer.read(128 * 1024 + 1))
        result = asyncio.run(capture(body))
        print(json.dumps({"ok": True, "result": result}))
    except Exception as exc:
        code = str(exc)
        known = {"SURVEY_LOGIN_UNSUPPORTED", "SURVEY_REDIRECT_NOT_GRANTED", "SURVEY_IDENTITY_UNCONFIRMED", "SURVEY_PAGE_TOO_LARGE"}
        print(json.dumps({"ok": False, "code": code if code in known else "SURVEY_BROWSER_BLOCKED_OR_UNSUPPORTED"}))


if __name__ == "__main__":
    main()
