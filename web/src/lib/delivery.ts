export type AssetKind = "source" | "rule" | "case" | "baseline";
export type AssetVersion = {
  asset_id: string; version_id: string; kind: AssetKind; number: number; current_revision: number;
  is_current: boolean; title: string; sha256: string; origin: string; created_by: string;
  dependencies: string[]; content: Record<string, unknown>; legacy_key: string | null;
  review: { decision: string; actor: string; purpose: string; reason: string } | null;
  executable: boolean;
  coverage_review?: { sha256?: string; error?: string; claims: { rule_version_id: string; obligation_id: string; precondition_indices: number[]; step_indices: number[]; expected_indices: number[]; action_ids: string[]; assertion_ids: string[]; evidence: string[]; obligation: { text: string } }[] };
};
export type Stage = {
  id: string; role: string; mode: string; state: string; revision: number; attempt: number;
  reason: string | null; contract_sha256: string;
  contract: { input_versions: { version_id: string }[]; limits: { deadline: string }; environment_id?: number; target_role?: string };
  output: { content: Record<string, unknown>; formal_approval: boolean } | null;
};
export type Todo = {
  id: string; stage_id: string; kind: string; state: string; revision: number; question: string;
  candidates: string[]; impact_versions: string[];
  answer: { text?: string; actor?: string; decision?: string } | null;
};
export type Workflow = {
  id: string; name: string; input_versions: string[]; stages: Stage[]; todos: Todo[];
  events: { id: string; event: string; actor: string; created_at: string }[];
  actions: { id: string; stage_id: string; action_key: string; state: string; protected: boolean; revision: number }[];
  budgets: { scope: string; stage_id: string | null; limits: { max_calls: number; max_tokens: number; max_steps: number; deadline: string }; calls: number; tokens: number; reserved_tokens: number }[];
};
export type RoleContract = { role: string; modes: string[]; capabilities: { name: string; version: string }[]; runtime_ready: boolean };

const messages: Record<string, string> = {
  COVERAGE_REVIEW_DIGEST_REQUIRED: "覆盖声明已变化，请刷新并重新核对条款、步骤和断言。",
  COVERAGE_REVIEW_DIGEST_CHANGED: "覆盖审核依据已变化，请刷新当前版本并重新核对。",
  COVERAGE_OBLIGATION_NOT_FOUND: "覆盖声明引用的条款不存在，请核对规则版本。",
  COVERAGE_PROOF_REFERENCE_INVALID: "覆盖声明的动作或断言引用无效。",
  CASE_CHANNEL_REQUIRED_OR_MISMATCH: "请核对测试渠道与各动作渠道。",
  V2_FIELDS_REQUIRE_NEW_CASE_VERSION: "渠道、变量和语义覆盖需要保存为 v2 用例新版本。",
  SELECT_EXACT_EXECUTION_TARGET: "此环境存在多个目标，请明确选择适配器目标。",
  DEFECT_REVISION_CONFLICT: "问题已有新的人工决定，请刷新后再处理。",
  HUMAN_DECISION_REQUIRED: "此操作需要人工确认。",
  CLASSIFY_BEFORE_FIX: "请先完成问题分类，再登记修复构建。",
  TRUSTED_FAILURE_REQUIRED_FOR_PRODUCT_CLASSIFICATION: "缺少可信失败证据，暂不能确认为产品缺陷。",
  COMPLETE_PASS_REQUIRED_FOR_CLOSURE: "指定复测尚未取得完整通过证据，不能关闭。",
  RETEST_FIX_BUILD_MISMATCH: "复测构建与登记的修复构建不一致。",
  RETEST_PREDATES_FIX_REGISTRATION: "此复测早于本次修复登记，请建立新的独立复测。",
  RETEST_BASIS_SUPERSEDED_REVIEW_REQUIRED: "复测依据已有变化，请重新审核并复测。",
  RETEST_RUNTIME_CHANGED_REVIEW_REQUIRED: "执行实现已有变化，请重新冻结清单并复测。",
  RETEST_PLAN_NOT_ADMISSIBLE: "复测清单未通过当前准入，请核对依据、能力和构建。",
  RETEST_REQUIRES_INDEPENDENT_DATA: "复测必须使用独立的新数据对象和数据空间。",
  RETEST_CASE_NOT_REVIEWED_REPLACEMENT: "所选用例不是原用例的新版或明确审核的替代版本。",
  CRITICAL_RULE_CANNOT_BE_EXCLUDED: "关键规则不能排除，覆盖分母继续保留。",
  CASE_RETIRED_OR_REPLACED: "此用例版本已废弃或被替代，请选择有效新版。",
  RULE_SCOPE_CHANGED: "规则范围已变化，请建立并审核新的回归基线。",
  REGRESSION_CASE_REVIEW_REQUIRED: "回归用例或其依据仍需审核。",
  CURRENT_REVIEW_REQUIRED_BEFORE_RETAIN: "当前版本及其依据需要先完成人工审核。",
  DEFECT_MUTATIONS_DISABLED: "缺陷状态变更已停用，历史与评论仍可查询。",
  RETEST_DISPATCH_DISABLED: "新复测派发已停用，历史尝试继续保留。",
  REGRESSION_MUTATIONS_DISABLED: "回归维护已停用，版本失效屏障继续生效。",
  UNRESOLVED_BUSINESS_ISSUE: "相关业务规则仍有未决问题，请先完成人工澄清。",
  UNRESOLVED_EXECUTION_CONDITION: "准备能力或页面入口尚未确认，执行继续阻塞。",
  CASE_SEMANTIC_REVIEW_REQUIRED: "请按新规则修订用例语义并保存新版，再提交审核。",
  AGENT_OUTPUT_SCHEMA_INVALID: "模型原稿不符合结构要求，已保留原始响应，可核对后明确重试。",
  MODEL_REQUEST_TIMEOUT_OUTCOME_UNKNOWN: "模型请求超时，费用按预占保留；请核对后明确重试。",
  CANDIDATE_ALREADY_ADOPTED: "该候选项已保存，请在已有资产上继续修订。",
  SURVEY_GRANT_EXPIRED_OR_REVOKED: "勘察授权已过期或撤销，请重新授权。",
  DELIVERY_GENERATION_DISABLED: "当前实例尚未启用模型生成。",
  HISTORICAL_BASELINE_REASON_REQUIRED: "使用历史基线须填写理由并核对目标构建。",
  CASE_TARGET_ROLE_MISMATCH: "用例目标角色与计划角色不一致。",
  OBSERVATION_INPUT_SCOPE_MISMATCH: "页面观察与本次所选资料范围不匹配，请重新选择。",
  UNIFIED_ADMISSION_REQUIRED: "请通过执行准入冻结清单，旧执行入口已关闭。",
  ASSET_REVISION_CONFLICT: "内容已有新版，请刷新后重新编辑。",
  REVIEW_VERSION_SUPERSEDED: "所选版本已过期，请核对最新内容。",
  DEPENDENCY_NOT_APPROVED: "引用的规则或用例尚未审核通过。",
  INPUT_VERSION_SUPERSEDED: "所选依据已被新版本替代，请重新选择。",
  TASK_INPUT_SUPERSEDED: "任务依据已有新版本，请重新设计该任务。",
  TASK_DEPENDENCY_SUPERSEDED: "任务引用的上游资料已有新版本。",
  VERSION_ALREADY_REVIEWED: "该版本已有审核决定，修改内容需创建新版。",
  TODO_ALREADY_DECIDED: "该待办已有回答，请刷新查看。",
  TODO_REVISION_CONFLICT: "该待办已变化，请刷新后再处理。",
  STAGE_REVISION_CONFLICT: "任务状态已变化，请刷新后再处理。",
  CASE_REQUIRES_CONFIRMED_RULE: "用例需要引用至少一条已确认规则。",
  FORMAL_SOURCE_REFERENCE_REQUIRED: "请为规则、用例或基线选择来源。",
  IMPORTED_VERSION_NEEDS_SOURCE_REVIEW: "导入资产来源尚未明确，请补充依据并保存新版。",
  DESIGN_RULE_NOT_CONFIRMED: "测试设计任务只能使用已确认的规则。",
  UNKNOWN_ACTION_STILL_PROTECTED: "仍有未核验动作，相关对象继续隔离。",
  TASK_DEADLINE_EXCEEDED: "任务已超过截止时间。",
  DELIVERY_WORKFLOW_DISABLED: "当前实例未开放测试工作流。",
  STAGE_LIMIT_EXCEEDS_WORKFLOW: "阶段预算或有效期超过工作任务的总上限。",
  WORKFLOW_BUDGET_NOT_CONFIGURED: "历史任务未设置共享预算，请新建有预算的工作任务。",
  OBJECT_IN_RECYCLE_BIN: "任务依据已移入回收站，请恢复后再处理。",
  REQUIRED_CONTEXT_TOO_LARGE_SPLIT_TASK: "必要上下文过长，请缩小任务范围；关键规则未被截断。",
  PERMANENT_DELETION_DISABLED_UNTIL_F01: "永久清理尚未开放，数据和证据继续保留。",
  ACTIVE_RUN_CANNOT_BE_DELETED: "运行尚未结束，暂不能移入回收站。",
  RETENTION_REVISION_CONFLICT: "回收状态已变化，请刷新后重试。",
  DELIVERY_QUEUE_DISABLED: "当前实例尚未启用消息队列。",
  QUEUE_CONFIGURATION_CONFLICT: "容量配置已变化，请刷新后重试。",
  MODEL_SHARED_BUDGET_EXHAUSTED: "共享模型预算已用尽。",
  MATERIAL_WARNINGS_MUST_BE_ACKNOWLEDGED: "请逐项核对解析警告。",
  MATERIAL_INCOMPLETE_CANNOT_PUBLISH: "材料提取不完整，需补充可解析材料后再保存。",
  MATERIAL_PARSE_HASH_CHANGED: "解析版本已变化，请刷新后重新核对。",
  MATERIAL_ALREADY_PUBLISHED_WITH_DIFFERENT_DECISION: "该解析记录已有保存决定，请刷新核对。",
  MATERIAL_SIZE_INVALID: "文件为空或超过当前上传上限。",
  MATERIAL_FORMAT_UNSUPPORTED: "当前支持 DOCX、文字 PDF、Markdown 和 XLSX。",
  SERVICE_REVISION_OR_STATE_CONFLICT: "解析任务已变化，请刷新后重试。",
  RETRIEVAL_INDEX_REQUIRED: "所选范围尚未完成索引构建，可先构建索引或明确选择关键词检索。",
  RETRIEVAL_INDEX_UNAVAILABLE: "索引暂不可用，仍可按来源完整阅读。",
  RETRIEVAL_INDEX_CHANGED: "索引校验失败，请保留现场并重新构建。",
  RETRIEVAL_MODEL_NOT_INSTALLED: "本地向量模型未安装，可使用关键词检索和来源阅读。",
  RETRIEVAL_VECTOR_DISABLED: "向量增强已停用，可切换关键词检索。",
  RETRIEVAL_MODEL_CHANGED_REBUILD_REQUIRED: "模型或索引配置已变化，需要重新构建索引。",
  RETRIEVAL_MODEL_CHANGED: "模型配置发生变化，请重新核对并构建索引。",
  RETRIEVAL_HEAD_CONFLICT: "索引版本已变化，请刷新后重新操作。",
  RETRIEVAL_BUILD_ALREADY_ACTIVE: "该版本已有构建任务，请先处理现有任务。",
  RETRIEVAL_EMBEDDING_TIMEOUT: "向量计算超时，可重试或切换关键词检索。",
  RETRIEVAL_EMBEDDING_UNAVAILABLE: "向量计算暂不可用，来源阅读仍可使用。",
  RETRIEVAL_QUERY_TOKEN_LIMIT: "查询内容超过向量模型上限，请缩短查询或使用关键词模式。",
  RETRIEVAL_SCOPE_CHANGED_RETRY: "资料或审核状态已变化，请重新检索。",
  RETRIEVAL_CHUNK_LIMIT: "当前检索范围过大，请缩小资料范围。",
};

export function deliveryMessage(code: string) { return messages[code] ?? code; }

export async function deliveryStagePost<T = unknown>(path: string, body: Record<string, unknown>, limits: {
  max_calls: number; max_tokens: number; max_steps: number; minutes: number;
}, latestDeadline?: string): Promise<T> {
  // Keep the same deadline and request key when retrying a lost HTTP response.
  const storage = `tp.delivery.deadline:${path}:${JSON.stringify({ body, limits })}`;
  let deadline = sessionStorage.getItem(storage);
  if (!deadline) {
    deadline = new Date(Math.min(Date.now() + limits.minutes * 60000,
      latestDeadline ? Date.parse(latestDeadline) : Infinity)).toISOString();
    sessionStorage.setItem(storage, deadline);
  }
  const { minutes: _minutes, ...budget } = limits;
  const result = await deliveryPost<T>(path, { ...body, limits: { ...budget, deadline } }, true);
  sessionStorage.removeItem(storage);
  return result;
}

export async function deliveryRequest<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, { credentials: "same-origin", headers: { "Content-Type": "application/json" }, ...init });
  const data = await response.json();
  if (!response.ok) {
    const code = typeof data.detail === "string" ? data.detail : data.detail?.code;
    throw new Error(messages[code] ?? (response.status === 422 ? "请检查必填内容、来源和任务类型。" : `操作未完成（${response.status}）`));
  }
  return data;
}

export async function deliveryPost<T>(path: string, body: Record<string, unknown>, idempotent = false): Promise<T> {
  const storage = `tp.delivery:${path}:${JSON.stringify(body)}`;
  let key = sessionStorage.getItem(storage);
  if (idempotent && !key) {
    key = crypto.randomUUID();
    sessionStorage.setItem(storage, key);
  }
  const value = await deliveryRequest<T>(path, { method: "POST", body: JSON.stringify(idempotent ? { ...body, request_key: key } : body) });
  if (idempotent) sessionStorage.removeItem(storage);
  return value;
}
