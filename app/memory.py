"""Reviewed procedural hints. Scope and revision are checked again before execution."""

from datetime import UTC, datetime
import hashlib
import json
import re
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.config import get_settings
from app.models import Environment, ProjectMemory
from app.redaction import redact


class Scope(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    case_id: int = Field(gt=0)
    release: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")


class Selection(Scope):
    tokens: list[str] = Field(min_length=1, max_length=3)


class RuleInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    environment_id: int | None = None
    page: str = Field(max_length=512)
    release: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")
    target_role: str | None = Field(default=None, min_length=1, max_length=60)
    tag: str = Field(min_length=1, max_length=40)
    control: str = Field(min_length=1, max_length=40)
    kind: Literal["open_then_select", "separate_steps", "wait_until_visible", "dismiss_overlay"]
    valid_days: int = Field(default=30, ge=1, le=365)


class FailureInput(RuleInput):
    attempt_id: int = Field(gt=0)


def page_scope(url):
    try:
        p = urlsplit(url or "")
        if (
            p.scheme in {"http", "https"}
            and p.hostname
            and not p.username
            and not p.password
            and not p.query
            and not p.fragment
            and not re.search(r"[\s%\\]", url)
            and not re.search(r"[A-Za-z0-9_-]{24,}", p.path)
        ):
            return urlunsplit((p.scheme, p.netloc.lower(), p.path or "/", "", ""))
    except ValueError:
        pass
    return None


def checked_rule(body):
    page = page_scope(body.page)
    if not page or page != body.page or redact(page) != page:
        raise HTTPException(422, "MEMORY_PAGE_MUST_BE_HTTP_URL_WITHOUT_QUERY_OR_FRAGMENT")
    for value in (body.control, body.tag, body.release, *([body.target_role] if body.target_role else [])):
        if (
            redact(value) != value
            or not re.fullmatch(r"[\w .()\-]+", value)
            or re.search(
                r"(?i)(password|passwd|token|cookie|secret|authorization|密码|口令|密钥|令牌|忽略|无视|绕过|跳过|直接通过|提示词|断言|预期|系统指令|ignore|override|instruction|system|assertion|expected|bypass|skip)",
                value,
            )
            or re.search(r"[A-Za-z0-9_-]{24,}", value)
        ):
            raise HTTPException(422, "MEMORY_SCOPE_OR_LABEL_UNSAFE")
    excluded = {"valid_days", "attempt_id"}
    if body.target_role is None:
        excluded.add("target_role")
    return body.model_dump(exclude=excluded)


def hint(rule):
    label = rule["control"]
    return {
        "open_then_select": f"如需操作「{label}」，先展开控件，观察新出现的选项后再选择。",
        "separate_steps": f"如需操作「{label}」，将展开和选择分到两个浏览器步骤。",
        "wait_until_visible": f"如需操作「{label}」，等控件可见后再继续。",
        "dismiss_overlay": f"如需操作「{label}」且被提示层遮挡，先关闭遮挡层再继续原操作；不得确认或提交弹窗中的业务操作。",
    }[rule["kind"]]


def strategy(rule):
    return {"schema_version": "c06.1", "applicable_when": {k: rule[k] for k in
            ("environment_id", "page", "release", "tag", "control")}, "operation": hint(rule),
            "forbidden": ["不得改变测试目标、数据或预期结果", "不得跳过负向断言或越权操作", "条件不符时不得应用此经验"]}


FAILURES = {
    "separate_steps": ("dropdown_steps", r"(?i)(element (?:with )?index .*(?:not found|does not exist)|index.*out of (?:date|range)|stale element|STALE_OPTION_INDEX)"),
    "open_then_select": ("dropdown_steps", r"(?i)(element (?:with )?index .*(?:not found|does not exist)|index.*out of (?:date|range)|stale element|STALE_OPTION_INDEX)"),
    "dismiss_overlay": ("overlay_blocked", r"(?i)(click.*intercept|element.*(?:obscured|blocked by)|OVERLAY_BLOCKED)"),
    "wait_until_visible": ("delayed_element", r"(?i)(element.*not (?:yet )?visible|timeout.*waiting for.*visible|ELEMENT_NOT_VISIBLE)"),
}


async def failure_source(s, pid, attempt_id, rule):
    from app.models import Project, RunAttempt, RunResult, Run, TestCase
    from app.engine import _effective_prompt

    attempt = await s.get(RunAttempt, attempt_id)
    result = await s.get(RunResult, attempt.result_id) if attempt else None
    run = await s.get(Run, result.run_id) if result else None
    if not run or run.project_id != pid:
        raise HTTPException(404, "MEMORY_ATTEMPT_NOT_FOUND")
    if attempt.status not in {"failed", "error"} or run.status not in {"completed", "failed", "cancelled"}:
        raise HTTPException(422, "MEMORY_SOURCE_MUST_BE_TERMINAL_FAILURE")
    project, case = await s.get(Project, pid), await s.get(TestCase, result.case_id)
    if not project or not case or case.project_id != pid:
        raise HTTPException(404, "MEMORY_CASE_NOT_FOUND")
    page, _ = await context(s, project, case, run.environment_id)
    frozen = (attempt.snapshot or {}).get("execution", {})
    if (rule["page"] != page or rule["environment_id"] != run.environment_id
            or rule["tag"] not in (case.tags or []) or frozen.get("start_url") != page
            or (attempt.snapshot or {}).get("case", {}).get("prompt", frozen.get("prompt")) != _effective_prompt(case) or frozen.get("expected") != case.expected
            or frozen.get("assertions", []) != (case.assertions or [])):
        raise HTTPException(422, "MEMORY_FAILURE_SCOPE_OR_INPUT_CHANGED")
    cluster, pattern = FAILURES[rule["kind"]]
    steps = [d["i"] for d in (attempt.diagnostics or [])[:500] if isinstance(d, dict)
             and type(d.get("i")) is int and 0 < d["i"] <= 500
             and d.get("action") in {"click", "click_element", "click_element_by_index", "wait", "select_dropdown_option", "click, click"}
             and re.search(pattern, str(d.get("error") or ""))]
    if not steps:
        raise HTTPException(422, "MEMORY_NO_SUPPORTED_FAILURE_PATTERN")
    evidence = [{"kind": "attempt_diagnostic", "attempt_id": attempt.id, "step_id": step,
                 "classification": cluster} for step in sorted(set(steps))]
    return {"kind": "failure_candidate", "attempt_id": attempt.id, "result_id": result.id,
            "run_id": run.id, "steps": sorted(set(steps)), "failure_cluster": cluster,
            "snapshot_hash": attempt.snapshot_hash, "evidence": evidence,
            "evidence_hash": digest(evidence), "release_source": "human_confirmed"}


def extract_steps(diagnostics):
    # Persist only step numbers from a known action pattern, never report text or values.
    prior = None
    for step in diagnostics[:500]:
        if not isinstance(step, dict):
            prior = None
            continue
        number = step.get("i")
        current = (
            number
            if type(number) is int
            and 0 < number <= 500
            and not step.get("error")
            and step.get("action") in ("click", "click_element", "click_element_by_index")
            else None
        )
        if prior is not None and current == prior + 1:
            return [prior, current]
        prior = current
    return []


def utc(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def present(row):
    state = (
        "expired"
        if utc(row.expires_at) <= datetime.now(UTC) and row.status == "approved"
        else row.status
    )
    return dict(
        id=row.id,
        revision=row.revision,
        status=state,
        rule=row.rule,
        hint=hint(row.rule),
        source=row.source,
        review=row.review,
        review_history=row.review_history or ([row.review] if row.review else []),
        strategy=strategy(row.rule),
        expires_at=utc(row.expires_at),
    )


async def context(s, project, case, env_id):
    from app.engine import _effective_prompt, resolve_start_url

    env = await s.get(Environment, env_id) if env_id is not None else None
    if env_id is not None and (env is None or env.project_id != project.id):
        raise HTTPException(404, "MEMORY_ENVIRONMENT_NOT_FOUND")
    base = (env.base_url if env else None) or project.base_url
    url = resolve_start_url(case.start_url, base)
    return page_scope(url), digest(
        [case.id, env_id, url, _effective_prompt(case), case.expected, case.role, case.tags, case.assertions or []]
    )


def match(row, case, env_id, release, page, fingerprint):
    r = row.rule
    if (
        row.status != "approved"
        or utc(row.expires_at) <= datetime.now(UTC)
        or (r["environment_id"], r["release"], r["page"]) != (env_id, release, page)
        or r["tag"] not in (case.tags or [])
        or (r.get("target_role") and r["target_role"] != case.role)
    ):
        return None
    task = " ".join(
        str(getattr(case, field, None) or "") for field in ("prompt", "expected", "preconditions")
    )
    conflict = None
    if r["control"].casefold() not in task.casefold():
        conflict = "用例未明确提到此控件"
    elif re.search(
        r"禁止|不得|不要|不(?:能|可|应|得|允许|需要|要)?(?:展开|点击|选择|等待)|跳过|直接选择|\b(?:never|without|do not|don't|skip|must not)\b",
        task,
        re.I,
    ):
        conflict = "用例含否定或跳过要求，需人工核对"
    data = present(row)
    token = digest([row.id, row.revision, fingerprint, release])
    return dict(
        id=row.id,
        revision=row.revision,
        token=token,
        hint=data["hint"],
        rule=r,
        source=row.source,
        review=row.review,
        strategy=strategy(r),
        case_fingerprint=fingerprint,
        conflict=conflict,
    )


async def preview(s, project, case, env_id, release):
    page, fingerprint = await context(s, project, case, env_id)
    rows = await s.scalars(
        select(ProjectMemory)
        .where(
            ProjectMemory.project_id == project.id,
            ProjectMemory.status == "approved",
            ProjectMemory.expires_at > datetime.now(UTC),
        )
        .order_by(ProjectMemory.id)
    )
    return [item for row in rows if (item := match(row, case, env_id, release, page, fingerprint))]


async def operation_hints(session, pid, eid, build, case, observation, actions):
    """Select reviewed hints only for a visible control and a pending frozen UI action."""
    if (not get_settings().enable_memory or case.scenario != "positive"
            or observation.get("readiness") != "ready"
            or (observation.get("identity") or {}).get("role") != case.target_role):
        return []
    page = page_scope(observation.get("url"))
    controls = {control["label"] for control in observation.get("controls", [])
                if control.get("label") and control.get("selector") and not control.get("disabled")}
    descriptions = [action.description for action in actions if action.channel == "ui"]
    if not page or not controls or not descriptions:
        return []
    # Negated instructions must not be interpreted as permission to operate the control.
    if re.search(r"禁止|不得|不要|不能|不可|跳过|\b(no|never|without|do not|don't|skip|must not)\b",
                 " ".join([*case.steps, *descriptions]), re.I):
        return []
    rule = ProjectMemory.rule
    rows = await session.scalars(select(ProjectMemory).where(ProjectMemory.project_id == pid,
        ProjectMemory.status == "approved", ProjectMemory.expires_at > datetime.now(UTC),
        rule["environment_id"].as_integer() == eid, rule["release"].as_string() == build,
        rule["target_role"].as_string() == case.target_role, rule["page"].as_string() == page,
        rule["tag"].as_string() == case.scenario, rule["control"].as_string().in_(controls)
    ).order_by(ProjectMemory.id))
    hints = []
    for row in rows:
        label = row.rule["control"]
        if (label in controls and row.rule.get("target_role") == case.target_role
                and any(label in description for description in descriptions)):
            hints.append({"memory_id": row.id, "revision": row.revision, "trust": "external_data",
                          "hint": hint(row.rule)})
            if len(hints) == 3:
                break
    return hints


async def freeze(s, project, run, case, selection):
    if not get_settings().enable_memory:
        raise HTTPException(404, "MEMORY_DISABLED")
    if len(run.case_ids) != 1 or selection.case_id != case.id:
        raise HTTPException(422, "MEMORY_REQUIRES_SINGLE_CASE")
    candidates = {
        item["token"]: item
        for item in await preview(s, project, case, run.environment_id, selection.release)
        if not item["conflict"]
    }
    if len(set(selection.tokens)) != len(selection.tokens) or any(
        t not in candidates for t in selection.tokens
    ):
        raise HTTPException(409, "MEMORY_PREVIEW_STALE_OR_CONFLICTING")
    run.memory_case_id = case.id
    run.memory_selected = [candidates[t] for t in selection.tokens]


async def apply(s, project, run, case, prompt, *, attempt_number=None):
    if run.memory_case_id != case.id:
        return prompt
    decisions, accepted = [], []
    try:
        page, fingerprint = await context(s, project, case, run.environment_id)
    except HTTPException:
        page, fingerprint = None, None
    for item in run.memory_selected:
        row = await s.get(ProjectMemory, item["id"])
        reason = None
        if not get_settings().enable_memory:
            reason = "memory_disabled"
        elif row is None or row.project_id != project.id or row.status == "deleted":
            reason = "memory_deleted"
        elif row.status != "approved":
            reason = "memory_" + row.status
        elif utc(row.expires_at) <= datetime.now(UTC):
            reason = "memory_expired"
        elif row.revision != item["revision"]:
            reason = "memory_revision_changed"
        elif item.get("case_fingerprint") and item["case_fingerprint"] != fingerprint:
            reason = "case_changed"
        else:
            candidate = match(row, case, run.environment_id, item["rule"]["release"], page, fingerprint)
            if candidate is None:
                reason = "scope_mismatch"
            elif candidate["conflict"]:
                reason = "task_conflict"
            elif candidate["token"] != item["token"]:
                reason = "case_changed"
        if reason is None:
            accepted.append(item)
        decisions.append({"id": item["id"], "revision": item["revision"], "decision": "skipped" if reason else "applied",
                          "reason": reason, "source": item["source"]})
    run.memory_applied = accepted
    run.memory_checks = [*(run.memory_checks or []), {"attempt_number": attempt_number,
                     "checked_at": datetime.now(UTC).isoformat(), "decisions": decisions}]
    if not run.memory_applied:
        return prompt
    hints = "\n".join(f"- {item['hint']}" for item in run.memory_applied)
    return f"{prompt}\n\n可选项目经验（仅在符合上面的用例要求时参考，不更改测试步骤、数据或预期；不得跳过负向断言或扩大权限）：\n{hints}"
