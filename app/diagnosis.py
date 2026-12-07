"""Versioned execution diagnosis. Codes come from runtime facts, never LLM prose."""

from __future__ import annotations

from collections import Counter
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.config import get_settings


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Impact(Contract):
    business_verdict: Literal["passed", "failed", "unknown"] = "unknown"
    explanation: str


class Details(Contract):
    http_status: int | None = None
    attempts: int | None = None
    elapsed_ms: int | None = None
    request_timeout_ms: int | None = None
    termination_reason: str | None = None


class Evidence(Contract):
    type: Literal["runtime", "judge", "step"]
    reference: str | None = None
    observation: str


class Diagnosis(Contract):
    schema_version: Literal["1.0"] = "1.0"
    status: Literal["passed", "failed", "error"]
    category: Literal["business", "model", "browser", "judge", "execution", "unknown"]
    code: str
    phase: Literal["agent", "judge", "capture", "setup", "execution", "unknown"]
    title: str
    summary: str
    source: Literal["runtime", "legacy"] = "runtime"
    run_id: int | None = None
    case_id: int | None = None
    result_id: int | None = None
    impact: Impact
    details: Details = Field(default_factory=Details)
    evidence: list[Evidence] = Field(default_factory=list)
    suggestions: list[str] = Field(default_factory=list)


# Safe, fixed observations: arbitrary exception bodies and model text are not copied.
RULES = {
    "EXECUTION_PROCESS_IPC_LOST": ("execution", "执行子进程通信中断", "未收到可信终态，已停止子进程及浏览器。", "核验网站已发生的写入后再决定是否重跑，不自动重放。"),
    "EXECUTION_PROCESS_PROTOCOL_INVALID": ("execution", "执行通信协议校验失败", "子进程消息身份、顺序、大小或格式不合法。", "检查进程版本及诊断时间线，核验业务副作用。"),
    "EXECUTION_PROCESS_TIMEOUT": ("execution", "执行子进程超时", "执行及清理预算已耗尽，父进程中止执行。", "检查模型和浏览器耗时，核验写入后再决定是否重跑。"),
    "EXECUTION_PROCESS_CHILD_ERROR": ("execution", "执行子进程异常", "子进程未能返回完整测试结果。", "检查诊断时间线和已有写入，不自动重放。"),
    "EXECUTION_PROCESS_CLEANUP_UNCONFIRMED": ("execution", "执行进程清理未确认", "未能证明进程树已停止，资源继续隔离。", "核验并停止残留进程，确认清理后处理隔离。"),
    "JUDGE_INSUFFICIENT_EVIDENCE": ("judge", "必要证据不足", "未能核验全部必要条件，不将该结果判为业务失败。", "补充终态或确定性断言，核验已有写操作后再决定是否重跑。"),
    "RUN_CANCELLED": ("execution", "运行已取消", "取消已传播，执行资源完成本地清理。", "已发生的网站操作不会自动回滚，必要时检查业务数据。"),
    "CANCEL_CLEANUP_UNCONFIRMED": ("execution", "取消清理待核验", "执行或浏览器清理未得到确认，隔离记录继续保留。", "停止旧进程和浏览器，核验已有操作及隔离占用后处置。"),
    "CANCEL_OWNER_UNREACHABLE": ("execution", "取消执行所有者失联", "未收到执行所有者的清理确认，未自动释放隔离占用。", "核验失联 Worker、浏览器与业务副作用后关闭隔离。"),
    "CANCEL_UNTRACKED_EXECUTION": ("execution", "取消遇到未跟踪执行", "该执行缺少本包的资源跟踪，无法确认是否已经停止。", "停止旧进程和浏览器后人工核验。"),
    "OUTBOX_CANCELLED": ("execution", "投递任务已取消", "任务在开始执行前已取消或原运行已删除。", "需要执行时重新提交运行。"),
    "OUTBOX_EXECUTION_NO_RESULT": ("execution", "执行未留下终态结果", "本次投递已处理，但执行器没有留下完整结果。", "检查日志及已有操作证据后决定是否重跑。"),
    "OUTBOX_EXECUTION_INTERRUPTED": ("execution", "投递执行中断待核验", "执行开始后中断，未自动重新领取或重放。", "核验旧进程和已产生的修改后处理隔离记录。"),
    "WORKER_HEARTBEAT_EXPIRED": ("execution", "Worker 心跳过期", "执行所有权已失效，旧执行不能再提交结果。", "停止旧进程并核验网站操作后，在故障恢复中处置。"),
    "WORKER_EXECUTION_NO_RESULT": ("execution", "Worker 未留下终态结果", "执行结束但没有完整测试结果。", "查看已有操作及执行日志，再决定是否提交新运行。"),
    "WORKER_INPUT_CHANGED": ("execution", "提交后的执行输入已变化", "用例或目标地址发生变化，本次任务未按新内容自动执行。", "关闭原任务并按当前内容重新提交运行。"),
    "WORKER_EXECUTION_INTERRUPTED": ("execution", "Worker 执行中断", "执行中断，保留原始证据并等待核验。", "核验进程和业务副作用；仅显式只读任务允许一次恢复。"),
    "WORKER_CLEANUP_UNCONFIRMED": ("execution", "Worker 资源清理未确认", "执行结束但浏览器或请求资源清理不确定。", "先处理资源隔离，再完成故障恢复核验。"),
    "MODEL_QUOTA_WAIT_TIMEOUT": ("execution", "等待模型请求额度超时", "模型端点的本地共享请求额度已用满，未开始新的模型请求。", "降低模型请求并发，检查端点额度及隔离占用。"),
    "MODEL_QUOTA_LEASE_LOST": ("execution", "模型请求额度失效", "请求期间未能确认共享额度所有权，已中止本地请求。", "检查共享数据库，核验模型请求隔离占用。"),
    "MODEL_QUOTA_STORE_UNAVAILABLE": ("execution", "模型额度存储不可用", "无法可靠读取或更新共享模型额度。", "恢复数据库连接后检查隔离占用。"),
    "MODEL_QUOTA_REQUEST_TIMEOUT": ("execution", "模型请求达到本地时限", "模型请求未在 B08 的请求时限内完成，已中止本地连接。", "检查模型延迟及请求时限。"),
    "MODEL_QUOTA_CLEANUP_UNCONFIRMED": ("execution", "模型请求清理未确认", "无法确认本地请求或响应流已关闭，额度保留隔离。", "停止相关进程并离线核验后处理额度。"),
    "MODEL_QUOTA_CONFIGURATION_MISMATCH": ("execution", "模型额度配置不一致", "共享端点仍有请求占用，进程配置与现有容量不一致。", "排空端点请求后统一所有进程配置。"),
    "MODEL_QUOTA_ENDPOINT_INVALID": ("execution", "模型额度端点无效", "无法按当前模型地址建立可靠的端点身份。", "检查模型 Base URL 及端点额度配置。"),
    "MODEL_QUOTA_HEARTBEAT_INVALID": ("execution", "模型额度续租配置无效", "续租间隔必须小于额度租约 TTL 的三分之一。", "统一并调整模型额度续租配置。"),
    "MODEL_QUOTA_CONTENTION": ("execution", "模型额度更新竞争", "未能在限定次数内完成共享额度原子更新。", "检查数据库负载后重试。"),
    "ACCOUNT_PROCESS_INTERRUPTED": ("execution", "账号持有者中断", "管理员离线核验旧执行已停止后释放了隔离账号。", "核验已有修改后再决定是否重新运行。"),
    "ACCOUNT_WAIT_TIMEOUT": ("execution", "等待账号超时", "账号被其他任务或隔离租约占用，未获得执行权限。", "检查账号租约，或配置独立测试账号。"),
    "ACCOUNT_LEASE_LOST": ("execution", "账号租约失效", "执行期间未能确认账号所有权，已停止本次任务。", "检查数据库和账号租约，核验已有修改后再决定是否重跑。"),
    "ACCOUNT_LEASE_STORE_UNAVAILABLE": ("execution", "账号租约存储不可用", "无法可靠读写账号所有权，执行已停止。", "恢复数据库连接并核验隔离租约。"),
    "ACCOUNT_CLEANUP_UNCONFIRMED": ("execution", "账号浏览器清理未确认", "无法确认旧执行或浏览器已退出，账号继续保留隔离。", "停止相关 Worker 并确认浏览器退出后离线处理租约。"),
    "ACCOUNT_ADMISSION_CANCELLED": ("execution", "账号任务已取消", "等待或执行期间收到取消信号。", "核验已执行步骤后再决定是否重跑。"),
    "ACCOUNT_IDENTITY_INVALID": ("execution", "账号站点无法识别", "账号互斥需要有效的 HTTP 或 HTTPS 目标地址。", "配置项目或环境的完整目标地址。"),
    "ACCOUNT_IDENTITY_MISMATCH": ("execution", "账号身份不匹配", "登录采集身份与当前持有的账号租约不一致。", "检查登录会话与密码凭据是否属于同一账号。"),
    "ACCOUNT_LEASE_CONTENTION": ("execution", "账号租约存储竞争", "账号租约未能在限定次数内完成原子更新。", "检查数据库负载后重新提交。"),
    "ACCOUNT_LEASE_SCOPE_REQUIRED": ("execution", "账号租约上下文缺失", "账号领取入口缺少受监督的执行上下文。", "检查账号租约调用路径。"),
    "ACCOUNT_HEARTBEAT_INVALID": ("execution", "账号续租配置无效", "续租间隔必须小于租约时限的三分之一。", "调整账号租约 TTL 与续租间隔。"),
    "SCHEDULER_QUEUE_TIMEOUT": ("execution", "排队等待超时", "用例未获得执行机会，已超过队列等待时限。", "检查队列容量和项目额度，稍后重新提交。"),
    "SCHEDULER_CANCELLED": ("execution", "排队任务已取消", "任务在开始执行前已取消。", "需要执行时重新提交。"),
    "SCHEDULER_CASE_DELETED": ("execution", "排队用例已删除", "用例在开始执行前已被删除。", "检查用例列表后重新提交。"),
    "SCHEDULER_EXECUTION_INTERRUPTED": ("execution", "执行未形成结果", "执行器返回时未留下完整结果。", "查看运行日志后重新执行。"),
    "SCHEDULER_PROCESS_INTERRUPTED": ("execution", "调度进程中断", "进程中断后未自动重放，原浏览器已由管理员离线核验。", "检查已有执行证据，再决定是否重新运行。"),
    "BROWSER_QUOTA_ERROR": ("execution", "浏览器额度或租约异常", "执行未取得可用浏览器额度，或运行期间失去有效租约。", "检查共享额度、租约状态和数据库连接。"),
    "MODEL_AUTHENTICATION": ("model", "模型认证失败", "模型服务拒绝了访问凭据。", "检查模型密钥及访问权限。"),
    "MODEL_REQUEST_REJECTED": ("model", "模型请求被拒绝", "模型服务拒绝请求参数或能力要求。", "检查模型能力及接口兼容性。"),
    "MODEL_RATE_LIMITED": ("model", "模型服务限流", "模型请求因限流未能完成。", "检查请求额度，降低并发后再执行。"),
    "MODEL_PROVIDER_ERROR": ("model", "模型服务异常", "模型服务返回临时服务错误。", "检查模型服务状态。"),
    "MODEL_NETWORK_ERROR": ("model", "模型连接异常", "模型请求发生网络传输错误。", "检查模型端点网络连接。"),
    "MODEL_REQUEST_TIMEOUT": ("model", "模型请求超时", "单次模型请求未在时限内完成。", "检查服务延迟和单请求时限。"),
    "MODEL_BUDGET_EXHAUSTED": ("model", "模型总预算耗尽", "模型请求或退避等待超过剩余总预算。", "检查模型延迟和用例时间预算。"),
    "JUDGE_INVALID_OUTPUT": ("judge", "裁判输出格式无效", "裁判输出不符合判定协议，未形成有效业务结论。", "检查裁判模型的结构化输出能力。"),
    "JUDGE_UNAVAILABLE": ("judge", "裁判调用异常", "裁判调用未能完成，未形成有效业务结论。", "检查裁判模型配置和服务状态。"),
    "BROWSER_NETWORK_POLICY_BLOCKED": ("browser", "浏览器访问被策略阻止", "浏览器请求超出授权站点或网络地址范围。", "核对报告中的访问策略记录，由项目所有者授权必要站点和内网网段；勿直接重跑写操作。"),
    "BROWSER_NETWORK_POLICY_INVALID": ("browser", "浏览器访问策略无效", "无法建立有效的项目网络访问边界，已停止执行。", "检查项目基础地址和访问策略，修复后提交新运行。"),
    "BROWSER_UNAVAILABLE": ("browser", "浏览器执行异常", "执行器捕获到浏览器连接或运行异常。", "检查 Chromium、目标地址及网络连通性。"),
    "BROWSER_NAVIGATION_FAILED": ("browser", "目标页面无法访问", "浏览器工具返回目标页面网络访问错误。", "检查目标站点、DNS 和网络连通性。"),
    "AGENT_INCOMPLETE": ("execution", "Agent 未完成任务", "执行结束时 Agent 未返回完成标记，无法形成业务结论。", "检查步骤上限和执行轨迹。"),
    "CASE_TIMEOUT": ("execution", "用例执行超时", "用例未在整体执行时限内完成。", "检查步骤轨迹及用例总时限。"),
    "CANCELLED": ("execution", "执行已取消", "执行收到取消信号，业务结果无法确认。", "检查已执行步骤后决定是否重新运行。"),
    "EXECUTION_ERROR": ("unknown", "执行异常，原因待排查", "现有证据不足以确定异常来源。", "结合执行轨迹排查，勿直接认定为网站缺陷。"),
}


def browser_error_code(error: str) -> str | None:
    # Call only with browser tool error fields, never model final answers.
    if any(token in error for token in ("net::ERR_CONNECTION_REFUSED", "net::ERR_NAME_NOT_RESOLVED",
                                        "net::ERR_CONNECTION_TIMED_OUT", "net::ERR_ADDRESS_UNREACHABLE")):
        return "BROWSER_NAVIGATION_FAILED"
    return None


def exception_code(exc: Exception, phase: str) -> str:
    """Classify caught exceptions only; do not scan agent/judge natural-language claims."""
    import httpx
    import openai
    from app.model_quota import ModelQuotaError
    from app.network_policy import NetworkPolicyError

    if isinstance(exc, NetworkPolicyError):
        return str(exc)

    source = exc
    for _ in range(8):
        if isinstance(source, ModelQuotaError):
            return str(source)
        source = getattr(source, "__cause__", None)
        if source is None:
            break

    status = getattr(exc, "status_code", None)
    if status in (401, 403):
        return "MODEL_AUTHENTICATION"
    if status == 429:
        return "MODEL_RATE_LIMITED"
    if isinstance(status, int) and status >= 500:
        return "MODEL_PROVIDER_ERROR"
    if isinstance(exc, (openai.APITimeoutError, httpx.TimeoutException)):
        return "MODEL_REQUEST_TIMEOUT"
    if isinstance(exc, (openai.APIConnectionError, httpx.TransportError)):
        return "MODEL_NETWORK_ERROR"
    if isinstance(exc, openai.BadRequestError):
        return "MODEL_REQUEST_REJECTED"
    if phase == "judge":
        return "JUDGE_UNAVAILABLE"
    module = type(exc).__module__
    if module.startswith(("playwright.", "cdp_use.", "browser_use.browser.")):
        return "BROWSER_UNAVAILABLE"
    return "EXECUTION_ERROR"


def build_diagnosis(result, *, code: str | None = None, phase: str = "execution",
                    budget=None, legacy: bool = False) -> dict | None:
    if not get_settings().enable_diagnostics or result.status not in ("passed", "failed", "error"):
        return None
    details = Details(elapsed_ms=getattr(result, "latency_ms", None))
    if legacy:
        category, code, phase = "unknown", "LEGACY_UNCLASSIFIED", "unknown"
        title, summary = "历史记录未分类", "此记录没有结构化诊断，不推断其故障来源。"
        suggestions = ["查看原始报告；需要分类证据时重新执行。"]
    elif budget is not None and budget.error is not None:
        error = budget.error
        phase = error.phase
        code = {
            "llm_authentication_error": "MODEL_AUTHENTICATION",
            "llm_request_rejected": "MODEL_REQUEST_REJECTED",
            "llm_total_budget_exhausted": "MODEL_BUDGET_EXHAUSTED",
        }.get(error.code) or {
            "rate_limited": "MODEL_RATE_LIMITED", "provider_error": "MODEL_PROVIDER_ERROR",
            "network_error": "MODEL_NETWORK_ERROR", "request_timeout": "MODEL_REQUEST_TIMEOUT",
        }.get(error.cause, "MODEL_BUDGET_EXHAUSTED")
        details = Details(http_status=error.status, attempts=error.attempts,
                          elapsed_ms=getattr(result, "latency_ms", None),
                          request_timeout_ms=int(budget.request_timeout_s * 1000),
                          termination_reason=error.code)
        category, title, summary, suggestion = RULES[code]
        suggestions = [suggestion]
    elif result.status in ("passed", "failed") and code is None:
        category, phase = "business", "judge"
        code = "ASSERTION_PASSED" if result.status == "passed" else "ASSERTION_FAILED"
        title = "业务判定通过" if result.status == "passed" else "业务判定未通过"
        summary = "裁判根据本次执行证据返回业务判定；该判定不等同于已确认网站根因。"
        suggestions = [] if result.status == "passed" else ["对照预期、截图和步骤复核；确认原因后再登记缺陷。"]
    else:
        code = code or ("CASE_TIMEOUT" if getattr(result, "timed_out", False) else "EXECUTION_ERROR")
        if getattr(result, "error", None) == "cancelled":
            code = "CANCELLED"
        category, title, summary, suggestion = RULES.get(code, RULES["EXECUTION_ERROR"])
        suggestions = [suggestion]
    verdict = result.status if category == "business" else "unknown"
    impact = Impact(business_verdict=verdict, explanation=(
        "这是基于执行证据的裁判结论，需结合证据复核。" if category == "business"
        else "未形成可确认的业务结论，不能据此认定被测网站存在缺陷。"))
    reference = getattr(result, "id", None)
    return Diagnosis(status=result.status, category=category, code=code, phase=phase,
                     run_id=getattr(result, "run_id", None), case_id=getattr(result, "case_id", None),
                     result_id=reference,
                     title=title, summary=summary, source="legacy" if legacy else "runtime",
                     impact=impact, details=details, suggestions=suggestions,
                     evidence=[Evidence(type="judge" if category == "business" else "runtime",
                                        reference=f"result:{reference}" if reference else None,
                                        observation=summary)]).model_dump()


def result_diagnosis(result) -> dict | None:
    if not get_settings().enable_diagnostics:
        return None
    saved = getattr(result, "diagnosis", None)
    if saved:
        try:
            validated = Diagnosis.model_validate(saved)
        except ValidationError:
            return build_diagnosis(result, legacy=True)
        # Executor results acquire database identities only when the engine persists them.
        validated.run_id = getattr(result, "run_id", None)
        validated.case_id = getattr(result, "case_id", None)
        validated.result_id = getattr(result, "id", None)
        for evidence in validated.evidence:
            if evidence.reference is None and validated.result_id is not None:
                evidence.reference = f"result:{validated.result_id}"
        return validated.model_dump()
    return build_diagnosis(result, legacy=True)


def diagnosis_summary(results) -> dict | None:
    if not get_settings().enable_diagnostics:
        return None
    diagnoses = [d for r in results if (d := result_diagnosis(r))]
    verdicts = Counter(d["impact"]["business_verdict"] for d in diagnoses)
    evaluated = verdicts["passed"] + verdicts["failed"]
    return {"business_passed": verdicts["passed"], "business_failed": verdicts["failed"],
            "unconfirmed": verdicts["unknown"],
            "business_pass_rate": verdicts["passed"] / evaluated if evaluated else None,
            "by_category": dict(Counter(d["category"] for d in diagnoses))}
