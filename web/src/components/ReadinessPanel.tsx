import { useEffect, useRef, useState } from "react";
import { Check, ArrowRight } from "lucide-react";
import { deliveryPost, deliveryMessage } from "../lib/delivery";

export type PreflightInput = { version_ids: string[]; environment_id: number; target_role: string; purpose: "design" | "execution"; target_id?: string; observation_ids?: string[] };
type Result = { ready: boolean; entries: { code: string; blocking: boolean; category: string; destination: string; version_id: string | null }[]; target: { adapter: string; build_id: string } | null; remaining_checks: string[] };
const names: Record<string, string> = { design: "分析设计", assets: "资产审核", execution: "执行与核验", survey: "网页勘察" };
const labels: Record<string, string> = { EXECUTION_TARGET_NOT_BOUND: "尚未绑定执行目标", EXECUTION_ACCOUNT_NOT_CONFIGURED: "目标角色尚未绑定测试账号", CASE_V2_TARGET_NOT_SUPPORTED: "目标尚未安装 v2 用例能力", FROZEN_REVIEW_MISSING_OR_CHANGED: "依据尚未审核或审核已变化", BASIS_SUPERSEDED: "依据已有新版本", UNRESOLVED_EXECUTION_CONDITION: "准备、页面或核验条件尚未解决", UNRESOLVED_BUSINESS_ISSUE: "业务含义尚未确认", EXECUTION_CAPABILITY_UNAVAILABLE: "所需执行或核验能力未安装", CASE_TARGET_ROLE_MISMATCH: "用例与所选目标角色不一致", ACTION_BINDING_NOT_INSTALLED: "动作绑定未安装" };

export function ReadinessPanel({ base, input, onNavigate }: { base: string; input: PreflightInput | null; onNavigate?: (tab: string) => void }) {
  const [result, setResult] = useState<Result | null>(null), [busy, setBusy] = useState(false), [error, setError] = useState("");
  const identity = JSON.stringify(input);
  const generation = useRef(0);
  useEffect(() => { generation.current++; setResult(null); setError(""); setBusy(false); return () => { generation.current++; }; }, [identity, base]);
  return <section className="min-w-0 space-y-3 border-y border-[var(--line)] py-4">
    <div className="flex flex-wrap items-center justify-between gap-3"><h3 className="text-sm font-semibold">就绪预检</h3><button type="button" className="inline-flex min-h-9 items-center gap-2 rounded border border-[var(--line)] px-3 py-2 text-sm disabled:opacity-40" disabled={busy || !input} onClick={() => { const current = ++generation.current; setBusy(true); setError(""); void deliveryPost<Result>(`${base}/preflight`, input!).then(value => { if (current === generation.current) setResult(value); }).catch(e => { if (current === generation.current) setError(e.message); }).finally(() => { if (current === generation.current) setBusy(false); }); }}><Check size={15} />检查条件</button></div>
    {error && <p role="alert" className="break-words text-sm text-red-600">{error}</p>}
    {result && <><p role="status" className="text-sm">{result.ready ? input?.purpose === "design" ? "可以开始设计" : "静态条件通过，待执行清单与初态核验" : "存在阻塞条件"}</p>{result.target && <p className="break-all text-xs text-ink-500">{result.target.adapter} · {result.target.build_id}</p>}
      {result.entries.map((entry, index) => <div key={`${entry.code}:${index}`} className="flex min-w-0 flex-wrap items-start justify-between gap-2 border-t border-[var(--line)] py-2 text-sm"><div className="min-w-0 flex-1 basis-48"><p className="break-words">{entry.blocking ? "待处理" : "执行前待补齐"} · {labels[entry.code] ?? deliveryMessage(entry.code)}</p><p className="text-xs text-ink-500">{names[entry.destination] ?? entry.destination}</p></div>{onNavigate && <button type="button" className="inline-flex min-h-9 items-center gap-1 text-sm" onClick={() => onNavigate(entry.destination)}><ArrowRight size={14} />前往处理</button>}</div>)}</>}
  </section>;
}
