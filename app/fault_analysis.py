"""Bounded deterministic diagnosis; checkpoints staged for original atomic SQL commit."""

from hashlib import sha256
import json
from typing import TypedDict

VERSION = 1
DEADLINE_SECONDS = 3
STEPS_PER_REQUEST = 10
CATEGORIES = {
    "model": ("模型请求异常", "核对模型服务状态、请求超时和额度。"),
    "browser": ("浏览器执行异常", "核对浏览器进程、页面加载和最后一步截图。"),
    "judge": ("裁判环节异常", "核对裁判输入证据及模型响应。"),
    "execution": ("执行资源或流程异常", "核对运行日志、资源状态和已发生的操作。"),
    "assertion": ("用例断言未通过", "对照用例预期与实际页面；需进一步确认根因。"),
    "unknown": ("证据不足", "保留原始报告，待取得更多证据后再确认根因。"),
}


class State(TypedDict, total=False):
    analysis_id: int
    snapshot_hash: str
    facts: dict
    visited: list[str]
    remaining_nodes: int
    remaining_model_calls: int
    remaining_tokens: int
    time_budget_seconds: int
    human: dict
    finding: dict
    needs_input: bool
    waiting: bool


def snapshot(row):
    from app.diagnosis import RULES

    code = (row.diagnosis or {}).get("code") if isinstance(row.diagnosis, dict) else None
    # Older reports may store a canonical runtime code directly in error.
    code = code if isinstance(code, str) and code in RULES else row.error
    code = code if isinstance(code, str) and code in RULES else None
    return {
        "result_id": row.id,
        "run_id": row.run_id,
        "status": row.status,
        "runtime_code": code,
        "runtime_category": RULES[code][0] if code else None,
        "recorded_steps": min(len(row.diagnostics or []), 500),
    }


def fingerprint(facts):
    return sha256(json.dumps(facts, sort_keys=True).encode()).hexdigest()


def step(state, name, **values):
    left = state["remaining_nodes"] - 1
    if left < 0:
        raise ValueError("node budget exhausted")
    return dict(visited=[*state.get("visited", []), name], remaining_nodes=left, **values)


def collect(state):
    if fingerprint(state["facts"]) != state["snapshot_hash"]:
        raise ValueError("invalid evidence snapshot")
    return step(state, "collect")


def inspect_evidence(state):
    facts = state["facts"]
    if facts["status"] not in {"failed", "error"}:
        raise ValueError("unsupported result status")
    return step(state, "inspect")


def classify(state):
    facts = state["facts"]
    runtime = facts["runtime_category"]
    human = state.get("human")
    category, refs = "unknown", ["result.status"]
    if runtime in {"model", "browser", "judge", "execution"}:
        category, refs = runtime, ["result.runtime_code"]
    elif human and human["observation"] != "unknown":
        category, refs = human["observation"], ["human.observation"]
    elif facts["status"] == "failed":
        category = "assertion"
    return step(state, "classify", finding={"category": category, "references": refs})


def verify(state):
    finding = state["finding"]
    facts = state["facts"]
    available = {"result.status"}
    if facts["runtime_code"]:
        available.add("result.runtime_code")
    if state.get("human"):
        available.add("human.observation")
    if not finding["references"] or not set(finding["references"]) <= available:
        raise ValueError("invalid reference")
    return step(
        state, "verify", needs_input=finding["category"] == "unknown" and not state.get("human")
    )


def publish(state):
    finding = state["finding"]
    title, suggestion = CATEGORIES[finding["category"]]
    return step(
        state,
        "publish",
        finding={**finding, "title": title, "suggestion": suggestion},
        waiting=False,
    )


def advance(result_id, *, facts=None, journal=(), human=None):
    from app.analysis_checkpoint import restore, seal
    if human is None:
        result = dict(analysis_id=result_id, snapshot_hash=fingerprint(facts), facts=facts,
            remaining_nodes=10, remaining_model_calls=0, remaining_tokens=0,
            time_budget_seconds=DEADLINE_SECONDS, waiting=False)
        for fn in (collect, inspect_evidence, classify, verify):
            result.update(fn(result))
        waiting = result['needs_input']
    else:
        result, waiting = restore(journal, 1, result_id)
        if not waiting:
            raise ValueError('analysis not waiting')
        result.update(step(result, 'human_review', human=human, waiting=False))
        result.update(classify(result))
        result.update(verify(result))
        waiting = False
    if not waiting:
        result.update(publish(result))
    view = {key: result[key] for key in ('analysis_id','snapshot_hash','facts','visited',
        'remaining_nodes','remaining_model_calls','remaining_tokens','time_budget_seconds')}
    view.update(status='waiting' if waiting else 'completed',
        finding=None if waiting else result['finding'], human=result.get('human'),
        interrupt={'reason':'缺少可用于分类的运行时证据','choices':list(CATEGORIES)} if waiting else None)
    return seal(result, 1, result_id, waiting), view
