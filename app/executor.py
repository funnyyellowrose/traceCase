"""Per-case executor: drive a real browser via browser-use (Playwright/CDP under the
hood), record video + trace, then judge pass/fail.

browser-use is imported lazily so `app.engine` can be imported (and unit-tested)
without the heavy browser stack installed.
"""

from __future__ import annotations

import asyncio
import base64
import glob
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass, field

from app.config import get_settings
from app.judge import judge
from app.llm_budget import execution_budget
from app.telemetry import span, traced
from app.redaction import redact, secret_scope, session_secrets, install_log_redaction, credential_mapping

# a page whose URL looks like a login/auth screen — used to detect a dead restored
# session (P3) and a capture that didn't actually log in (P2.5). Apps typically redirect an
# unauthenticated visit to /login, so the URL trail is a reliable signal.
_LOGIN_URL_RE = re.compile(r"login|sign-?in|/auth\b", re.I)

# Every element index in a step comes from the snapshot taken BEFORE the step's actions.
# A dropdown/popover's options don't exist in that snapshot, so an index planned for them
# in the same step points at unrelated page content — clicking it closes the popup without
# selecting, and the next snapshot shows it closed again. That loop cost a VRS run 20
# identical steps against a Base UI multi-select.
_POPUP_RULE = """
Opening a dropdown, select, combobox, date picker, autocomplete, menu or any other popover
MUST be the LAST action of the step. Its options do not exist yet in the page state you are
looking at, so any index you pick for them in the same step is a guess at unrelated content.
End the step after the opening click, read the next page state, then click the real option.
If a popup looks open but you cannot find its options in the page state, do NOT click a
nearby index — say so and try keyboard selection (type to filter, arrow keys, Enter) instead.
""".strip()

# The app under test is on a private network. When its URL failed to load the agent kept
# "looking for the site" on Google/Baidu, which cannot reach it either — that burned whole
# runs (VRS runs 28/29 timed out searching, run 39 searched for a localhost URL).
_SCOPE_RULE = """
You are testing ONE web application, reachable only at the URL you were started on. Never
navigate to a search engine, and never look for the application on the public internet: it
is on a private network and is not indexed anywhere. If the page fails to load
(ERR_CONNECTION_REFUSED, DNS error, timeout), do not go looking for an alternative address
— report the exact URL and the exact browser error and stop. That is the useful result.
""".strip()


def _last_url_is_login(history) -> bool:
    """True if the agent's final page looked like a login screen (read from history —
    robust, unlike probing the live browser after the run)."""
    urls = _safe(lambda: history.urls()) or []
    last = next((u for u in reversed(urls) if u), None)
    return bool(last and _LOGIN_URL_RE.search(last))


@dataclass(frozen=True)
class CaseSpec:
    case_id: int
    prompt: str
    expected: str = ""
    start_url: str | None = None
    login_state: str | None = field(default=None, repr=False)  # storage_state JSON string
    login_username: str | None = None  # robot account for per-run prompt-login
    login_password: str | None = field(default=None, repr=False)
    timeout_s: int = 0  # 0 => fall back to settings.case_timeout_s
    max_steps: int = 0  # 0 => fall back to settings.case_max_steps
    # RunResult id — the artifact folder. Keying artifacts by case_id made every re-run of
    # a case overwrite the previous run's screenshots/video, so old reports silently showed
    # the newest run's frames. 0 falls back to the case id (nothing constructs a spec
    # without a result row today; the fallback just keeps paths well-formed).
    result_id: int = 0
    attempt_id: int = 0
    network_policy: dict | None = None
    run_id: int = 0
    assertions: list[dict] = field(default_factory=list)
    memory_context: dict | None = None


@dataclass
class ResultSpec:
    case_id: int
    status: str = "error"  # passed | failed | error
    video_url: str | None = None
    trace_url: str | None = None
    steps: list = field(default_factory=list)
    diagnostics: list = field(
        default_factory=list
    )  # per-step [{i,action,thought,result,error,screenshot}]
    judge_reason: str | None = None
    final_answer: str | None = None
    latency_ms: int = 0
    error: str | None = None
    auth_failed: bool = False  # restored session was dead (ended on a login page) → self-heal
    timed_out: bool = False  # hit the wall-clock cap → a re-attempt cannot change the outcome
    llm_budget_failed: bool = False  # B02 already owns model retries; do not restart the case
    diagnosis: dict | None = None
    resource_failed: bool = False
    verdict: dict | None = None
    terminal_evidence: dict | None = None
    execution_modes: dict | None = None


def _read_b64(path: str | None) -> str | None:
    """A local file as base64, or None. Used to hand the judge the final frame."""
    if not path:
        return None
    try:
        with open(path, "rb") as fh:
            return base64.b64encode(fh.read()).decode()
    except OSError:
        return None


def _newest(pattern: str) -> str | None:
    hits = sorted(glob.glob(pattern), key=os.path.getmtime, reverse=True)
    return hits[0] if hits else None


def _build_diagnostics(history) -> list[dict]:
    """Per-step timeline from a browser-use AgentHistoryList: what the model thought,
    the action it took, the result/error, and the local screenshot path (uploaded later).
    Reads history.history directly so it works even when a run is cut short by timeout."""
    items = list(getattr(history, "history", None) or [])
    paths = _safe(lambda: history.screenshot_paths()) or []
    steps: list[dict] = []
    for i, h in enumerate(items):
        mo = getattr(h, "model_output", None)
        thought = ""
        actions: list[str] = []
        if mo is not None:
            thought = (
                getattr(mo, "thinking", None) or getattr(mo, "next_goal", None) or ""
            ).strip()
            for a in getattr(mo, "action", None) or []:
                dumped = a.model_dump(exclude_none=True) if hasattr(a, "model_dump") else {}
                actions.extend(dumped.keys())
        results = list(getattr(h, "result", None) or [])
        error = next((r.error for r in results if getattr(r, "error", None)), None)
        content = "\n".join(str(r.extracted_content) for r in results if getattr(r, "extracted_content", None))
        parameters = [a.model_dump(exclude_none=True) for a in (getattr(mo, "action", None) or [])
                      if hasattr(a, "model_dump")]
        steps.append(
            {
                "i": i + 1,
                "action": ", ".join(actions) or "—",
                "thought": thought,
                "result": (content or "")[:6000],
                "parameters": redact(parameters),
                "error": (error or "")[:600],
                "screenshot": paths[i] if i < len(paths) else None,  # local path; uploaded below
            }
        )
    return steps


def build_task(spec: CaseSpec, report_language: str) -> str:
    """The instruction handed to the agent. Split out so the login-fallback rule below is
    testable without a browser."""
    parts = []
    if spec.start_url:
        parts.append(f"First go to {spec.start_url}.")
    # ALWAYS hand over the credentials, restored session or not. An expired session lands
    # the agent on the login page, and withholding them there left it either giving up
    # ("缺少登录凭据") or inventing a password and tripping the app's 「请求过于频繁」
    # rate limit for every other case in the run.
    if spec.login_username:
        parts.append(
            "If a login page is shown, log in with username <secret>tp_username</secret> and "
            "password <secret>tp_password</secret>, reading and answering any simple captcha; "
            "if a first-login password change is forced, set a new valid password and continue. "
            "Use exactly this username and password — never invent credentials, and if login "
            "is refused (rate limited, wrong password) stop and report it instead of retrying."
        )
    prompt = spec.prompt
    for name, value in (("tp_password", spec.login_password), ("tp_username", spec.login_username)):
        if value:
            prompt = prompt.replace(value, f"<secret>{name}</secret>")
    parts.append(f"Then perform this task: {redact(prompt)}")
    parts.append(
        f"Write all of your thinking, reasoning, evaluation and the final answer in {report_language}."
    )
    return " ".join(parts)


async def execute_case(spec: CaseSpec, on_step=None, should_abort=None) -> ResultSpec:
    from app.execution_admission import legacy_guard
    legacy_guard("browser_executor")
    from app.browser_quota import BrowserQuotaError, supervised

    completed = None

    async def operation():
        nonlocal completed
        from app.llm import llm_config

        config = await llm_config()
        install_log_redaction()
        with secret_scope(config.api_key, spec.login_username, spec.login_password,
                          *session_secrets(spec.login_state)):
            if get_settings().enable_execution_process:
                from app.execution_process import execute

                completed = await execute(spec, on_step, should_abort)
            else:
                completed = await _execute_case(spec, on_step, should_abort)
            from app.evidence_policy import modes

            completed.execution_modes = modes(spec)
            for name in ("steps", "diagnostics", "diagnosis", "judge_reason", "final_answer", "error", "verdict", "terminal_evidence"):
                setattr(completed, name, redact(getattr(completed, name)))
        return completed

    try:
        return await supervised(operation, should_abort=should_abort)
    except BrowserQuotaError as exc:
        from app.diagnosis import build_diagnosis

        result = completed or ResultSpec(case_id=spec.case_id)
        result.status, result.error, result.resource_failed = "error", str(exc), True
        from app.verdicts import decision

        result.verdict = decision("execution_error", str(exc))
        result.diagnosis = build_diagnosis(result, code="BROWSER_QUOTA_ERROR", phase="execution")
        return result


async def _execute_case(spec: CaseSpec, on_step=None, should_abort=None) -> ResultSpec:
    """Run one NL test case in a fresh browser. Never raises — errors are captured.

    on_step(live_steps): optional async callback invoked after every browser-use step
    with the running list of {i, action, thought, screenshot} — powers the live view.
    should_abort(): optional async predicate checked every step; True stops the agent
    (that is how cancelling a run reaches a case that is already driving a browser)."""
    from app.storage import upload

    s = get_settings()
    res = ResultSpec(case_id=spec.case_id)
    t0 = time.monotonic()
    timeout_s = spec.timeout_s or s.case_timeout_s
    budget = execution_budget(timeout_s)
    art = f"runs/{spec.result_id or spec.case_id}"  # this attempt's artifact folder
    if spec.attempt_id:
        art += f"/attempts/{spec.attempt_id}"
    final_shot: str | None = None
    diagnostic_code = None
    diagnostic_phase = "setup"
    from app.evidence_policy import modes

    res.execution_modes = modes(spec)
    private_media = res.execution_modes["privacy_mode"] == "protected"

    with tempfile.TemporaryDirectory(prefix=f"tp_case_{spec.case_id}_") as workdir:
        video_dir = os.path.join(workdir, "video")
        trace_dir = os.path.join(workdir, "trace")
        os.makedirs(video_dir, exist_ok=True)
        os.makedirs(trace_dir, exist_ok=True)

        browser = None
        agent = None
        model = None
        network = None
        live_steps: list[dict] = []
        max_steps = spec.max_steps or s.case_max_steps
        try:
            from browser_use import Agent, Browser

            from app.llm import browser_use_llm
            from app.cancellation import checkpoint

            await checkpoint()
            from app.network_policy import make_proxy, NetworkPolicyError

            network = make_proxy(None, spec.network_policy) if spec.network_policy is not None else make_proxy(spec.start_url)
            if network.enabled and spec.start_url and not network.permits(spec.start_url):
                network.deny("start_origin_denied", spec.start_url)
                raise NetworkPolicyError("BROWSER_NETWORK_POLICY_BLOCKED")
            await network.start()

            # ponytail: record_video_dir / traces_dir are the Playwright-context recording
            # knobs. Their exact names on Browser/BrowserProfile drift across browser-use
            # releases — verify against the pinned version at first install and adjust here only.
            browser = Browser(
                headless=True,
                keep_alive=True,
                # never fetch the default uBlock/cookie extensions — that download is a
                # blocking call with no internet in the container (it froze the API).
                enable_default_extensions=False,
                record_video_dir=None if private_media else video_dir,
                traces_dir=None,
                **network.browser_options(),
            )
            from app.browser_quota import track_browser

            track_browser(browser)
            from app.execution_timeline import emit

            emit("browser_registered", run_id=spec.run_id, result_id=spec.result_id, attempt_id=spec.attempt_id)
            # Prefer restoring a captured session bundle so the agent starts logged in
            # (cookies + storage seeded at document-start via CDP — not the storage_state=
            # launch path, which drops sessionStorage and detaches CDP → blank screenshots).
            if spec.login_state:
                await _safe_async(lambda: _restore_session(browser, spec.login_state))
            task = build_task(spec, s.report_language)

            async def _step_cb(browser_state, model_output, step_no):
                await checkpoint()
                # stream each step live: model thought + action + current screenshot.
                # browser-use keeps screenshots in-memory (not on disk), so grab one via
                # CDP here rather than relying on browser_state.screenshot / screenshot_paths.
                try:
                    thought = (
                        getattr(model_output, "thinking", None)
                        or getattr(model_output, "next_goal", None)
                        or ""
                    ).strip()
                    actions: list[str] = []
                    for a in getattr(model_output, "action", None) or []:
                        d = a.model_dump(exclude_none=True) if hasattr(a, "model_dump") else {}
                        actions.extend(d.keys())
                    shot_url = None
                    png = None if private_media else await _safe_async(lambda: browser.take_screenshot())
                    if png:
                        p = os.path.join(workdir, f"live-{step_no}.png")
                        data = png if isinstance(png, bytes) else base64.b64decode(png)
                        with open(p, "wb") as f:  # noqa: ASYNC230 — tiny one-shot write
                            f.write(data)
                        shot_url = await _swallow(upload(p, f"{art}/live-{step_no}.png"))
                    live_steps.append(
                        {
                            "i": step_no,
                            "action": ", ".join(actions) or "…",
                            "thought": redact(thought),
                            "result": "",
                            "error": "",
                            "screenshot": shot_url,
                        }
                    )
                    if on_step is not None:
                        await on_step(list(live_steps))
                    if should_abort is not None and await should_abort():
                        res.error = "cancelled"
                        _safe(lambda: agent.stop())
                except Exception:
                    pass

            async def _budget_stop():
                from app.model_quota import client_error

                await checkpoint()
                return (budget is not None and budget.error is not None) or client_error(
                    getattr(model, "http_client", None)) is not None

            model = await browser_use_llm(budget=budget)
            async def _after_step(current_agent):
                nonlocal final_shot
                await checkpoint()
                if current_agent.history.is_done():
                    from app.verdicts import capture_terminal

                    res.terminal_evidence, final_shot = await capture_terminal(
                        browser, spec, len(current_agent.history.history), private_media)
                    if final_shot:
                        path = os.path.join(workdir, "terminal.png")
                        with open(path, "wb") as stream:
                            stream.write(base64.b64decode(final_shot))
                        res.terminal_evidence["screenshot_url"] = await _swallow(upload(path, f"{art}/terminal.png"))

            agent = Agent(
                task=task,
                llm=model,
                browser=browser,
                sensitive_data=credential_mapping(spec.start_url, spec.login_username,
                                                  spec.login_password, spec.login_state),
                use_vision=False if private_media else True,
                register_new_step_callback=_step_cb,
                extend_system_message=f"{_SCOPE_RULE}\n\n{_POPUP_RULE}",
                **({"register_should_stop_callback": _budget_stop,
                    "llm_timeout": int(timeout_s) + 1,
                    "step_timeout": int(timeout_s) + 1} if budget is not None or s.enable_model_quota or s.enable_cancel_propagation else {}),
            )
            # nested so a timeout/agent error still lets us harvest agent.history below —
            # wait_for cancels the coroutine and never returns, so we must read agent.history
            # (built up in-place) rather than the run() return value.
            try:
                diagnostic_phase = "agent"
                async with span("browser_agent"):
                    emit("agent_start", run_id=spec.run_id, result_id=spec.result_id)
                    await asyncio.wait_for(
                        agent.run(max_steps=max_steps, on_step_end=_after_step),
                        timeout=budget.remaining if budget is not None else timeout_s,
                    )
                    emit("agent_finished", run_id=spec.run_id, result_id=spec.result_id)
            except TimeoutError:
                res.error = f"timeout after {timeout_s}s"
                res.timed_out = True
            except Exception as exc:
                from app.diagnosis import exception_code

                diagnostic_code = exception_code(exc, "agent")
                res.error = f"{type(exc).__name__}: {exc}"[:500]
        except Exception as exc:  # browser/agent setup failure
            from app.diagnosis import exception_code

            diagnostic_code = exception_code(exc, "setup")
            res.error = res.error or f"{type(exc).__name__}: {exc}"[:500]
        finally:
            if browser is not None:
                from app.browser_quota import remember_process

                remember_process(browser)
                from app.execution_timeline import emit

                emit("browser_stop_start", run_id=spec.run_id, result_id=spec.result_id)
                # Browser exposes stop()/kill(), not close(); stop() flushes the video file.
                await _safe_async(lambda: browser.stop())
                emit("browser_stop_end", run_id=spec.run_id, result_id=spec.result_id)
            if model is not None:
                await _safe_async(lambda: model.http_client.aclose())
            if network is not None:
                await network.close()

        if budget is not None and budget.error is not None and res.error != "cancelled":
            res.error = str(budget.error)
            res.llm_budget_failed = True
        elif budget is not None and res.timed_out:
            res.error = f"case_total_budget_exhausted: limit={timeout_s}s"
            res.llm_budget_failed = True
        from app.model_quota import client_error

        quota_fault = client_error(getattr(model, "http_client", None))
        if quota_fault:
            res.error, res.resource_failed = str(quota_fault), True
            diagnostic_code, diagnostic_phase = str(quota_fault), "agent"

        # harvest diagnostics from the agent's history regardless of outcome (the whole
        # point: a timed-out/failed case still shows what the model thought and did).
        # live_steps already carry per-step screenshots (uploaded in the callback); the
        # history adds each step's result/error, which we merge in by index.
        history = getattr(agent, "history", None) if agent is not None else None
        if history is not None:
            res.final_answer = _safe(lambda: history.final_result()) or ""
            res.steps = _safe(lambda: history.action_names()) or []
            # P3: we restored a session but the agent ended on a login page → session dead.
            # Signal the engine to invalidate + re-capture + retry once.
            if spec.login_state:
                res.auth_failed = _last_url_is_login(history)
            hist = _safe(lambda: _build_diagnostics(history)) or []
            for i, ls in enumerate(live_steps):
                if i < len(hist):
                    ls["result"] = hist[i].get("result", "")
                    ls["error"] = hist[i].get("error", "")
                    ls["parameters"] = hist[i].get("parameters", [])
            res.diagnostics = redact(live_steps or hist)
        else:
            res.diagnostics = live_steps
        if private_media:
            for item in res.diagnostics:
                item["screenshot"] = None

        if network is not None:
            summary = network.summary()
            res.diagnostics.append({"i": len(res.diagnostics) + 1, "action": "network_policy",
                                    "thought": "", "result": json.dumps(summary), "error": "",
                                    "screenshot": None})
            if (network.blocked_count and (res.error or not network.connected)
                    and not res.llm_budget_failed and not res.resource_failed):
                diagnostic_code = "BROWSER_NETWORK_POLICY_BLOCKED"
                res.error = diagnostic_code
                res.resource_failed = True
        if diagnostic_code in ("BROWSER_NETWORK_POLICY_BLOCKED", "BROWSER_NETWORK_POLICY_INVALID"):
            res.resource_failed = True

        history_path = os.path.join(workdir, "history.json")
        # Persist an explicit allowlist; raw browser history embeds DOM and images.
        if history is not None:
            with open(history_path, "w", encoding="utf-8") as stream:
                json.dump(redact({"schema_version": "b14.1", "steps": res.diagnostics,
                                  "final_answer": res.final_answer}), stream, ensure_ascii=False)

        # A bare "timeout after 600s" reads the same whether the agent was one step from
        # done or stuck on step 3 — and those want opposite fixes (raise the budget vs.
        # fix the case). VRS run 45's seven timeouts had all reached step 21-29 of 30.
        if res.timed_out and not res.llm_budget_failed:
            res.error = (
                f"timeout after {timeout_s}s (reached step {sum(d.get('action') != 'network_policy' for d in res.diagnostics)}/{max_steps})"
            )

        # collect + upload artifacts (best-effort; missing artifacts don't fail the case)
        video = _newest(os.path.join(video_dir, "*"))
        history_file = os.path.join(workdir, "history.json")
        if video and not private_media:
            res.video_url = await _swallow(upload(video, f"{art}/{os.path.basename(video)}"))
        if os.path.exists(history_file):
            res.trace_url = await _swallow(upload(history_file, f"{art}/history.json"))
        # Live screenshots are pre-action frames; only the explicit post-action hook
        # above may supply terminal evidence. Never substitute a frame by mtime.

    res.latency_ms = int((time.monotonic() - t0) * 1000)
    if diagnostic_code and diagnostic_code.startswith("MODEL_QUOTA_"):
        res.resource_failed = True

    if s.enable_diagnostics and not res.error and history is not None:
        from app.diagnosis import browser_error_code

        last_error = str(next((d for d in reversed(res.diagnostics)
                              if d.get("action") != "network_policy"), {}).get("error") or "")
        if _safe(lambda: history.is_successful()) is not True:
            diagnostic_code = browser_error_code(last_error)
            if diagnostic_code is None and _safe(lambda: history.is_done()) is False:
                diagnostic_code = "AGENT_INCOMPLETE"
            if diagnostic_code:
                res.error = diagnostic_code
                diagnostic_phase = "agent"

    if res.error:
        res.status = "error"
        from app.verdicts import decision

        res.verdict = decision("execution_error", diagnostic_code or res.error)
    else:
        verdict = await judge(
            redact(spec.expected),
            redact(res.final_answer or ""),
            redact(res.steps),
            task=redact(spec.prompt),
            # the browser's own read-backs ("Clicked div role=option …", "Typed …", errors)
            evidence=[
                json.dumps({"step_id": d.get("i"), "parameters": d.get("parameters", []),
                            "results": d.get("result"), "error": d.get("error")}, ensure_ascii=False)
                for d in (res.diagnostics or []) if d.get("action") != "network_policy"
            ],
            screenshot_b64=final_shot,
            budget=budget,
            terminal=res.terminal_evidence,
            assertions=spec.assertions,
        )
        res.status = verdict.status
        res.judge_reason = verdict.reason
        res.verdict = getattr(verdict, "detail", None)
        diagnostic_code = getattr(verdict, "code", None)
        diagnostic_phase = "judge"
        if verdict.status == "error":
            res.error = verdict.reason
            res.llm_budget_failed = budget is not None and budget.error is not None
            res.resource_failed = bool(diagnostic_code and diagnostic_code.startswith("MODEL_QUOTA_"))
    if budget is not None:
        res.latency_ms = int((time.monotonic() - t0) * 1000)
    from app.diagnosis import build_diagnosis

    res.diagnosis = build_diagnosis(res, code=diagnostic_code, phase=diagnostic_phase, budget=budget)
    return res


@traced("session_capture")
async def capture_session(base_url: str, username: str, password: str, *, network_policy=None) -> str:
    from app.execution_admission import legacy_guard
    legacy_guard("legacy_login_capture")
    from app import account_leases
    from app.browser_quota import supervised

    async def operation():
        if get_settings().enable_account_leases:
            await account_leases.acquire([(None, base_url, username)])
        from app.llm import llm_config

        config = await llm_config()
        install_log_redaction()
        with secret_scope(config.api_key, username, password):
            try:
                if get_settings().enable_execution_process:
                    from app.execution_process import run_child

                    return await supervised(lambda: run_child("capture", {
                        "base_url": base_url, "username": username, "password": password,
                        "network_policy": network_policy,
                    }, timeout_s=get_settings().case_timeout_s))
                return await supervised(lambda: _capture_session(base_url, username, password,
                    **({"network_policy": network_policy} if network_policy is not None else {})))
            except Exception as exc:
                from app.account_leases import AccountLeaseError
                from app.llm_budget import ModelBudgetError
                from app.model_quota import ModelQuotaError
                from app.network_policy import NetworkPolicyError

                if isinstance(exc, (AccountLeaseError, ModelBudgetError, ModelQuotaError, NetworkPolicyError)):
                    raise
                raise RuntimeError(redact(f"{type(exc).__name__}: {exc}")) from None

    return await account_leases.supervised(operation)


async def _capture_session(base_url: str, username: str, password: str, *, network_policy=None) -> str:
    """Log into base_url with a test account server-side and return the captured
    storage_state as a JSON string. The agent reads simple captchas. Raises on failure."""
    from browser_use import Agent, Browser

    from app.llm import browser_use_llm

    s = get_settings()
    from app.cancellation import checkpoint

    await checkpoint()
    # keep_alive so the CDP session survives after agent.run() — otherwise
    # export_storage_state() fails with "Root CDP client not initialized".
    from app.network_policy import make_proxy, NetworkPolicyError

    network = make_proxy(None, network_policy) if network_policy is not None else make_proxy(base_url)
    if network.enabled and not network.permits(base_url):
        raise NetworkPolicyError("BROWSER_NETWORK_POLICY_BLOCKED")
    from app.browser_quota import track_browser

    browser = None
    budget = execution_budget(s.case_timeout_s)
    model = None
    try:
        await network.start()
        browser = Browser(headless=True, keep_alive=True, enable_default_extensions=False,
                          **network.browser_options())
        track_browser(browser)
        task = (
            f"Go to {base_url}. Log in with username <secret>tp_username</secret> "
            "and password <secret>tp_password</secret>. "
            "If a simple math or text captcha is shown, read it from the page and enter the answer. "
            "If a first-login password change is forced, set a new valid password and continue. "
            "Finish only once you are on a logged-in page (no longer on the login screen)."
        )
        async def _budget_stop():
            from app.model_quota import client_error

            await checkpoint()
            return (budget is not None and budget.error is not None) or client_error(
                getattr(model, "http_client", None)) is not None

        model = await browser_use_llm(budget=budget, phase="capture")
        agent = Agent(
            task=task, llm=model, browser=browser,
            sensitive_data=credential_mapping(base_url, username, password),
            use_vision=False,
            **({"register_should_stop_callback": _budget_stop,
                "llm_timeout": int(s.case_timeout_s) + 1,
                "step_timeout": int(s.case_timeout_s) + 1} if budget is not None or s.enable_model_quota or s.enable_cancel_propagation else {}),
        )
        await asyncio.wait_for(
            agent.run(max_steps=s.case_max_steps),
            timeout=budget.remaining if budget is not None else s.case_timeout_s,
        )
        if budget is not None and budget.error is not None:
            raise budget.error
        from app.model_quota import client_error

        quota_fault = client_error(getattr(model, "http_client", None))
        if quota_fault:
            raise quota_fault
        if network.blocked_count and not network.connected:
            raise NetworkPolicyError("BROWSER_NETWORK_POLICY_BLOCKED")
        # P2.5: never store a garbage bundle — if login didn't actually complete (agent still
        # on a login page), fail loudly so the caller falls back to prompt-login instead of
        # caching a tokenless session that would make every future case fail.
        if _last_url_is_login(agent.history):
            raise RuntimeError("login did not complete — still on a login page after capture")
        # Full bundle: cookies + per-origin localStorage AND sessionStorage (CDP format).
        # Restored later via CDP (_restore_session), so sessionStorage-based auth
        # survives — unlike the Playwright storage_state format, which drops it.
        state = await browser._cdp_get_storage_state()  # noqa: SLF001 — private API, pinned to browser-use 0.13.x
        return json.dumps(state, ensure_ascii=False)
    except Exception:
        from app.model_quota import client_error

        quota_fault = client_error(getattr(model, "http_client", None))
        if quota_fault:
            raise quota_fault from None
        raise
    finally:
        from app.browser_quota import remember_process

        if browser is not None:
            remember_process(browser)
            await _safe_async(lambda: browser.kill())
        if model is not None:
            await _safe_async(lambda: model.http_client.aclose())
        await network.close()


@traced("session_restore")
async def _restore_session(browser, bundle_json: str) -> None:
    """Restore a captured session bundle (from capture_session / _cdp_get_storage_state)
    so the agent starts logged in, WITHOUT the storage_state= launch path:
      - cookies via CDP Storage.setCookies
      - localStorage + sessionStorage seeded at document-start via
        Page.addScriptToEvaluateOnNewDocument, so they exist before the app's own JS runs
        (this is what makes sessionStorage-based auth survive).
    Best-effort: a restore failure just means the agent may see a login page."""
    bundle = json.loads(bundle_json)
    await browser.start()  # idempotent; needed so a CDP target exists before we inject
    # cookies best-effort on their own: a legacy (Playwright-format) bundle may not map
    # cleanly to CDP setCookies, but must NOT block the storage seed below (which is what
    # carries sessionStorage-based auth).
    cookies = bundle.get("cookies") or []
    if cookies:
        await _safe_async(lambda: browser._cdp_set_cookies(cookies))  # noqa: SLF001
    origins: dict[str, dict] = {}
    for o in bundle.get("origins") or []:
        ls = {i["name"]: i["value"] for i in (o.get("localStorage") or [])}
        ss = {i["name"]: i["value"] for i in (o.get("sessionStorage") or [])}
        if ls or ss:
            origins[o["origin"]] = {"localStorage": ls, "sessionStorage": ss}
    if origins:
        # seed each key ONLY if absent. This script runs on *every* new document, so an
        # unconditional setItem re-writes stale values the app just updated — e.g. an app that
        # compares localStorage.DVADMIN3_VERSION against /version-build and reload()s on a
        # mismatch, so re-seeding the old version reloaded the page ~19x/s forever (blank
        # DOM + hung CDP screenshots → the agent sees an empty page). sessionStorage
        # survives same-tab reloads, so auth still restores on the first document.
        seed = (
            "(function(){var D=" + json.dumps(origins, ensure_ascii=False) + ";try{"
            "var d=D[location.origin];if(d){"
            "for(var k in d.localStorage)"
            "if(localStorage.getItem(k)===null)localStorage.setItem(k,d.localStorage[k]);"
            "for(var k in d.sessionStorage)"
            "if(sessionStorage.getItem(k)===null)sessionStorage.setItem(k,d.sessionStorage[k]);"
            "}}catch(e){}})();"
        )
        await browser._cdp_add_init_script(seed)  # noqa: SLF001 — private, pinned to browser-use 0.13.x


def _safe(fn):
    try:
        return fn()
    except Exception:
        return None


async def _safe_async(fn):
    try:
        return await fn()
    except Exception:
        return None


async def _swallow(coro):
    try:
        return await coro
    except Exception:
        return None
