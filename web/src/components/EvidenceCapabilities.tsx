import type { ExecutionModes } from "../lib/api";

const reasons: Record<string, string> = {
  session_state_present: "使用登录态",
  login_credentials_present: "使用登录凭据",
  sensitive_prompt_detected: "任务中检测到敏感字段",
  sensitive_input_detected: "预期结果、URL 或断言中检测到敏感字段",
  historical_mode_not_recorded: "历史记录未保存模式",
};
const labels = { screenshots: "截图", video: "录像", vision: "Agent 视觉", terminal_dom: "终态 DOM", browser_trace: "原始浏览器轨迹" };

export function ExecutionPrivacyNotice() {
  return <p aria-label="运行隐私限制" className="break-words text-xs text-ink-500">
    使用登录态、凭据或已识别敏感输入时，将禁用截图、录像、视觉与终态 DOM，结果可能证据不足。页面文本仍可能发送给模型；实际模式会保存在报告中。
  </p>;
}

export function EvidenceCapabilities({ modes, preview = false }: { modes?: ExecutionModes | null; preview?: boolean }) {
  const unknown = !modes || modes.privacy_mode === "unknown";
  return <section aria-label="隐私与证据能力" className="space-y-2 border-t border-[var(--line)] py-3 text-sm">
    <div className="font-medium">{preview ? "预计执行模式" : "本次执行模式"}：{unknown ? "未知" : modes.privacy_mode === "protected" ? "隐私保护" : "标准"}</div>
    <div className="break-words text-xs text-ink-500">privacy_mode: {modes?.privacy_mode ?? "unknown"} · evidence_mode: {modes?.evidence_mode ?? "unknown"}</div>
    {unknown ? <p className="text-ink-500">模式未记录，不根据当前配置推断。</p> : <>
      <dl className="grid grid-cols-2 gap-x-4 gap-y-1">
        {Object.entries(labels).map(([key, name]) => <div key={key} className="flex min-w-0 flex-wrap justify-between gap-x-2">
          <dt>{name}</dt><dd>{modes.capabilities[key as keyof typeof labels] === null ? "未知" : modes.capabilities[key as keyof typeof labels] ? "允许" : "禁用"}</dd>
        </div>)}
      </dl>
      <p className="break-words text-ink-600">{modes.reasons.map(code => reasons[code] ?? code).join("；") || "未触发登录态或已识别敏感字段保护"}。原始浏览器轨迹始终禁用。</p>
      {modes.privacy_mode === "protected" && <p className="text-amber-700">缺少视觉与终态 DOM，部分测试可能返回证据不足。</p>}
      <p className="text-xs text-ink-500">页面文本仍可能发送给模型；脱敏覆盖已配置凭据、会话值与已识别敏感格式，不代表任意网页信息均已脱敏。允许媒体不代表一定采集成功。</p>
    </>}
    {preview && <p className="text-xs text-ink-500">按当前账号与用例预估，执行时重新判定并保存实际模式。</p>}
  </section>;
}
