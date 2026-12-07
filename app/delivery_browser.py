"""Minimal Playwright child with bounded commands and synchronous write authorization IPC."""
import asyncio
import base64
import json
import os
import signal
import sys
import threading
import time
from urllib.parse import urlsplit, parse_qs

MAX_FRAME = 2 * 1024 * 1024
PHASE = "startup"


def emit(value):
    sys.stdout.write(json.dumps(value, ensure_ascii=False) + "\n")
    sys.stdout.flush()


async def receive():
    line = await asyncio.to_thread(sys.stdin.buffer.readline, MAX_FRAME + 1)
    if not line or len(line) > MAX_FRAME:
        raise EOFError("BROWSER_PARENT_DISCONNECTED")
    return json.loads(line)


def parent_watchdog():
    parent = os.getppid()
    while True:
        if os.getppid() != parent or os.getppid() == 1:
            os.killpg(os.getpgrp(), signal.SIGKILL)
        time.sleep(.2)


async def run():
    global PHASE
    from playwright.async_api import async_playwright
    threading.Thread(target=parent_watchdog, daemon=True).start()
    emit({"event": "ready", "pid": os.getpid()})
    body = await receive()
    origin, policy, namespace = body["origin"], body["policy"], body["namespace"]
    origin_parts = urlsplit(origin)
    auth, credentials = body["authentication"], body.get("credentials")
    bootstrap = True
    bootstrap_login_sent = False
    active_channel = None
    blocked = []
    async with async_playwright() as pw:
        PHASE = "launch"
        browser = await pw.chromium.launch(executable_path=pw.chromium.executable_path, headless=True,
            args=["--disable-background-networking", "--disable-sync"])
        context = await browser.new_context(service_workers="block", accept_downloads=False,
            storage_state=body.get("storage_state"), viewport={"width": 1280, "height": 900})
        await context.route_web_socket("**/*", lambda ws: ws.close())
        page = await context.new_page()
        page.set_default_timeout(5000)
        page.set_default_navigation_timeout(10000)

        async def identity():
            response = await context.request.get(origin + policy["identity_path"], timeout=5000, max_redirects=0)
            return await response.json() if response.status == 200 else None

        async def route(handle):
            nonlocal bootstrap_login_sent
            request = handle.request
            parsed = urlsplit(request.url)
            if (parsed.scheme, parsed.netloc) != (origin_parts.scheme, origin_parts.netloc):
                blocked.append("CROSS_ORIGIN_REQUEST_BLOCKED")
                return await handle.abort()
            if request.method != "GET" and parsed.query:
                blocked.append("WRITE_QUERY_NOT_APPROVED")
                return await handle.abort()
            if request.method == "GET":
                detail_prefix = policy.get("scoped_detail_prefix")
                scoped_detail = bool(detail_prefix and parsed.path.startswith(detail_prefix)
                    and parsed.path[len(detail_prefix):] and "/" not in parsed.path[len(detail_prefix):])
                allowed = scoped_detail or parsed.path in {"/", "/api/build"} or parsed.path.startswith("/static/") or parsed.path in policy["read_paths"]
                if not allowed:
                    blocked.append("READ_SCOPE_BLOCKED")
                    return await handle.abort()
                if parsed.path in policy["scoped_lists"] and parse_qs(parsed.query).get("namespace", ["demo"]) != [namespace]:
                    return await handle.fulfill(status=200, json=policy["scoped_lists"][parsed.path])
                response = await handle.fetch(max_redirects=0, timeout=10000)
                if 300 <= response.status < 400:
                    blocked.append("REDIRECT_NOT_GRANTED")
                    return await handle.abort()
                if scoped_detail and response.status == 200:
                    try:
                        scoped = (await response.json()).get("namespace") == namespace
                    except (ValueError, AttributeError):
                        scoped = False
                    if not scoped:
                        blocked.append("READ_SCOPE_BLOCKED")
                        return await handle.abort()
                return await handle.fulfill(response=response)
            try:
                data = request.post_data_json if request.post_data else {}
            except Exception:
                data = None
            if bootstrap and not bootstrap_login_sent and request.method == "POST" and parsed.path == policy["login_path"] and credentials:
                if auth["initial_state"] == "authenticated" and auth["allow_login"] and data == credentials:
                    bootstrap_login_sent = True
                    return await handle.continue_()
            actual_identity = await identity()
            envelope = {"path": parsed.path, "method": request.method, "body": data, "identity": actual_identity,
                "channel": active_channel}
            emit({"event": "write_request", "request": envelope})
            permit = await receive()
            if not permit.get("allow"):
                blocked.append(permit.get("reason", "BUSINESS_WRITE_NOT_APPROVED"))
                return await handle.abort()
            try:
                headers = await request.all_headers()
                headers.update({"X-Execution-Request-ID": permit["action_record_id"], "X-Execution-Namespace": namespace,
                    "X-Execution-Group-ID": permit.get("competition_group", "")})
                sent_ns = time.monotonic_ns()
                response = await handle.fetch(max_redirects=0, timeout=10000, headers=headers)
                text = await response.text()
                encoded = text.encode("utf-8")
                emit({"event": "write_result", "action_record_id": permit["action_record_id"],
                    "status": response.status, "sent_ns": sent_ns, "received_ns": time.monotonic_ns(),
                    "body": encoded[:1000000].decode("utf-8", errors="ignore"),
                    "body_complete": len(encoded) <= 1000000, "request": envelope,
                    "wire": {"request_headers": headers, "request_body": request.post_data,
                        "response_headers": response.headers_array}})
                # Parent commits observed outcome before releasing the browser action.
                await receive()
                if 300 <= response.status < 400:
                    return await handle.abort()
                await handle.fulfill(response=response)
            except Exception:
                emit({"event": "write_unknown", "action_record_id": permit["action_record_id"]})
                await handle.abort()

        await context.route("**/*", route)

        # A click completing does not imply its fetch/render handler has finished.
        pending = set()
        last_activity = time.monotonic()

        def started(request):
            nonlocal last_activity
            if request.resource_type in {"fetch", "xhr"}:
                pending.add(request)
                last_activity = time.monotonic()

        def finished(request):
            nonlocal last_activity
            if request in pending:
                pending.discard(request)
                last_activity = time.monotonic()

        page.on("request", started)
        page.on("requestfinished", finished)
        page.on("requestfailed", finished)

        async def observation():
            from delivery_observation import snapshot
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                if not pending and time.monotonic() - last_activity >= .1:
                    break
                await asyncio.sleep(.025)
            # Let promise continuations/render settle, then read all DOM fields
            # together in one evaluation rather than a sequence of stale reads.
            result = await snapshot(page)
            result["readiness"] = "pending" if pending else "ready"
            result["blocked"] = list(blocked)
            if credentials:
                def clean(value):
                    if isinstance(value, str):
                        for secret in credentials.values():
                            if isinstance(secret, str) and secret:
                                value = value.replace(secret, "[redacted]")
                        return value
                    if isinstance(value, dict):
                        return {key: clean(item) for key, item in value.items()}
                    if isinstance(value, list):
                        return [clean(item) for item in value]
                    return value
                result = clean(result)
            # The host checks actual login identity before redacting model input.
            result["identity"] = await identity()
            return result

        try:
            PHASE = "navigation"
            await page.goto(origin, wait_until="domcontentloaded")
            if auth["initial_state"] == "authenticated":
                PHASE = "authentication"
                if body.get("storage_state"):
                    if not auth["allow_session_reuse"]:
                        raise ValueError("SESSION_REUSE_NOT_APPROVED")
                elif auth["allow_login"] and credentials:
                    await page.locator(policy["username_selector"]).fill(credentials["username"])
                    await page.locator(policy["password_selector"]).fill(credentials["password"])
                    await page.locator(policy["login_selector"]).click()
                else:
                    raise ValueError("AUTHENTICATED_INITIAL_STATE_NOT_AVAILABLE")
                await page.locator(policy["identity_selector"]).wait_for()
                if policy.get("namespace_selector"):
                    PHASE = "namespace"
                    await page.locator(policy["namespace_selector"]).fill(namespace)
                    await page.locator(policy["refresh_selector"]).click()
                    await page.locator(policy["namespace_selector"]).wait_for()
            bootstrap = False
            PHASE = "commands"
            emit({"event": "response", "result": await observation()})
            while True:
                command = await receive()
                tool = command["tool"]
                if tool == "close":
                    break
                try:
                    active_channel = "api" if tool == "attempt" else "ui" if tool in {"click", "fill", "select"} else None
                    async with asyncio.timeout(15):
                        if tool in {"click", "fill", "select", "wait"}:
                            from delivery_observation import control_is_current
                            if not await control_is_current(page, command["selector"]):
                                emit({"event": "response", "result": {**(await observation()),
                                    "error": "STALE_CONTROL_REFERENCE", "reason": "OBSERVE_AND_SELECT_CURRENT_CONTROL"}})
                                continue
                            locator = page.locator(command["selector"])
                            if tool == "click":
                                await locator.click()
                            elif tool == "fill":
                                await locator.fill(command["value"])
                            elif tool == "select":
                                await locator.select_option(command["value"])
                            else:
                                await locator.wait_for(state="visible", timeout=command.get("timeout_ms", 5000))
                        elif tool == "attempt":
                            template = command.get("trusted_template") or body.get("attempts", {}).get(command["action_id"])
                            if template is None:
                                raise ValueError("APPROVED_NEGATIVE_ATTEMPT_NOT_AVAILABLE")
                            payload = dict(template["body"]) if isinstance(template["body"], dict) else template["body"]
                            if not template.get("preserve_body") and template["path"] not in {policy["login_path"], policy["logout_path"]}:
                                import uuid
                                payload["request_key"] = uuid.uuid4().hex
                            await page.evaluate("async x => { const r=await fetch(x.path,{method:x.method,headers:{'Content-Type':'application/json'},body:JSON.stringify(x.body)}); await r.text(); }", {**template, "body": payload})
                        elif tool == "capture":
                            values = {}
                            for check in command["assertions"]:
                                if check["type"] in {"business_field", "structured"}:
                                    continue
                                value = {"parameters_sha256": check["parameters_sha256"], "available": False}
                                try:
                                    if check["type"] == "url":
                                        actual = page.url
                                    else:
                                        loc = page.locator(check["parameters"]["selector"])
                                        count = await loc.count()
                                        if check["type"] == "element_exists":
                                            actual = count > 0
                                        elif count == 1:
                                            actual = (await loc.inner_text())[:4000]
                                        else:
                                            raise ValueError("not_unique")
                                    value.update(available=True, actual=actual)
                                except Exception:
                                    pass
                                values[check["id"]] = value
                            shot = await page.screenshot(mask=[page.locator("input, textarea"), page.locator(policy["identity_selector"])])
                            emit({"event": "response", "result": {"assertions": values, "screenshot": base64.b64encode(shot).decode(), "url": page.url,
                                "identity": await identity()}})
                            continue
                        elif tool == "collect_order_list":
                            if not policy.get("order_list_collection"):
                                raise ValueError("PAGE_COLLECTION_NOT_INSTALLED")
                            from pathlib import Path
                            sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
                            from app.page_collections import collect_order_list
                            result = await collect_order_list(page, namespace, command["declaration"])
                            emit({"event": "response", "result": result})
                            continue
                        elif tool != "observe":
                            raise ValueError("BROWSER_TOOL_NOT_INSTALLED")
                        emit({"event": "response", "result": await observation()})
                except Exception as error:
                    emit({"event": "response", "result": {"error": type(error).__name__, "reason": "CONTROL_UNAVAILABLE_OR_REQUEST_BLOCKED"}})
                finally:
                    active_channel = None
        finally:
            await browser.close()


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except BaseException as error:
        emit({"event": "fatal", "code": type(error).__name__, "phase": PHASE})
