import { useEffect, useState } from "react";
import { Search, Play } from "lucide-react";
import { api, type FaultAnalysis } from "../lib/api";
import { Button } from "./ui";

const categories: Record<string, string> = {
  model: "模型请求异常", browser: "浏览器执行异常", judge: "裁判环节异常",
  execution: "执行流程异常", assertion: "断言未通过", unknown: "仍无足够证据",
  website: "网站缺陷假设", agent: "Agent 误操作假设", infrastructure: "基础设施故障",
};
const nodes: Record<string, string> = {
  collect: "读取快照", inspect: "检查证据", classify: "归类",
  verify: "核验引用", human_review: "人工补充", publish: "输出",
  read: "读取证据", analyze: "分析证据",
};

export function FaultAnalysisPanel({ resultId, enabled = true }: { resultId: number; enabled?: boolean }) {
  const [analysis, setAnalysis] = useState<FaultAnalysis | null | undefined>();
  const [observation, setObservation] = useState("unknown");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [mode, setMode] = useState("rules");
  useEffect(() => {
    let current = true;
    void api.readFaultAnalysis(resultId).then(data => { if (current) setAnalysis(data); })
      .catch(e => { if (current) { if (enabled) setError(String(e)); else setAnalysis(null); } });
    return () => { current = false; };
  }, [resultId, enabled]);
  const submit = async (fn: () => Promise<FaultAnalysis>) => {
    setBusy(true); setError("");
    try { setAnalysis(await fn()); }
    catch (e) {
      setError(String(e));
      void api.readFaultAnalysis(resultId).then(setAnalysis).catch(() => {});
    } finally { setBusy(false); }
  };
  if (!enabled && !analysis) return null;
  return <section aria-label="故障分析" className="mb-4 space-y-2 border-t border-[var(--line)] pt-3 text-sm">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h2 className="font-semibold">故障分析</h2>
      {enabled && analysis === null && <div className="flex max-w-full flex-wrap items-center gap-2">
        <select aria-label="诊断策略" value={mode} disabled={busy} onChange={e => setMode(e.target.value)}
          className="max-w-full rounded border border-[var(--line)] bg-[var(--panel)] px-2 py-1">
          <option value="rules">规则诊断</option><option value="single">单角色深入分析</option>
          <option value="parallel">双角色复核（实验）</option>
        </select>
        <Button size="sm" variant="outline" disabled={busy}
          onClick={() => void submit(() => api.startFaultAnalysis(resultId, mode))}><Search size={15} />分析原因</Button>
      </div>}
    </div>
    {error && <p role="alert" className="break-words text-xs text-red-600">{error}</p>}
    {analysis === undefined && !error && <p className="text-xs text-ink-500">加载中…</p>}
    {analysis && <>
      <p className="break-words text-xs text-ink-500">{analysis.visited.map(node => nodes[node] ?? node).join(" → ")}</p>
      <p className="break-words text-xs text-ink-500">结果 #{analysis.facts.result_id} · {analysis.facts.status}
        {analysis.facts.runtime_code && ` · ${analysis.facts.runtime_code}`} · 记录 {analysis.facts.recorded_steps} 步</p>
      {enabled && analysis.status === "waiting" && <div className="flex flex-wrap items-center gap-2">
        <span className="text-amber-700">等待人工补充</span>
        <select aria-label="人工观察" className="max-w-full rounded border border-[var(--line)] bg-[var(--panel)] px-2 py-1"
          value={observation} disabled={busy} onChange={e => setObservation(e.target.value)}>
          {Object.entries(categories).filter(([key]) => analysis.version === 2
            ? ["website", "agent", "infrastructure", "unknown"].includes(key)
            : !["website", "agent", "infrastructure"].includes(key))
            .map(([key, label]) => <option value={key} key={key}>{label}</option>)}
        </select>
        <Button size="sm" variant="outline" disabled={busy}
          onClick={() => void submit(() => api.resumeFaultAnalysis(resultId, analysis.revision, observation))}><Play size={15} />继续分析</Button>
      </div>}
      {analysis.finding && <>
        <p className="font-medium">{analysis.finding.title ?? categories[analysis.finding.category ?? "unknown"]}</p>
        {analysis.finding.phenomenon && <p className="break-words">现象：{analysis.finding.phenomenon}</p>}
        {analysis.finding.hypothesis && <p className="break-words">根因假设：{analysis.finding.hypothesis}</p>}
        {!!analysis.finding.conflicts?.length && <p className="break-words">冲突：{analysis.finding.conflicts.join("；")}</p>}
        {!!analysis.finding.missing?.length && <p className="break-words">尚缺：{analysis.finding.missing.join("；")}</p>}
        <p>{analysis.finding.suggestion}</p>
        <p className="text-xs text-ink-500">依据：{analysis.finding.references.map(ref =>
          ref === "human.observation" ? `人工观察（${categories[analysis.human?.observation ?? "unknown"]}）` :
            ref === "result.runtime_code" ? analysis.facts.runtime_code : ref).join("、") || "无可引用的归因证据"}</p>
        {analysis.human && <p className="text-xs text-ink-500">人工判断：{categories[analysis.human.observation]}（保留原证据结论）</p>}
      </>}
      {analysis.facts.evidence && <details className="text-xs"><summary>诊断证据（{analysis.facts.evidence.length}）</summary>
        {analysis.facts.evidence.map(item => <div key={item.id} className="mt-2 break-words">
          <span className="font-medium">{item.id} · {item.source}</span>
          <pre className="whitespace-pre-wrap break-words">{JSON.stringify(item.value, null, 2)}</pre>
        </div>)}
      </details>}
      {!!analysis.roles?.length && <details className="text-xs"><summary>角色复核（{analysis.roles.length}）</summary>
        {analysis.roles.map(role => <div key={role.role} className="mt-2 space-y-1 break-words">
          <p className="font-medium">{{ single: "综合角色", business: "业务角色", execution: "执行角色" }[role.role] ?? role.role} · {role.status}</p>
          {role.finding && <><p>{categories[role.finding.category] ?? role.finding.category}：{role.finding.hypothesis}</p>
            <p>引用：{role.finding.references.join("、") || "无"}</p></>}
        </div>)}
      </details>}
      {analysis.version === 2 && <p className="text-xs text-ink-500">分析耗时 {analysis.latency_ms ?? 0} ms · 输入 / 输出 token：
        {analysis.tokens ? `${analysis.tokens.input} / ${analysis.tokens.output}` : "未计量"}</p>}
      {enabled && (analysis.history?.length ?? 0) < 3 && <div className="flex max-w-full flex-wrap items-center gap-2">
        <select aria-label="深入分析策略" value={mode === "rules" ? "single" : mode} disabled={busy}
          onChange={e => setMode(e.target.value)} className="max-w-full rounded border border-[var(--line)] bg-[var(--panel)] px-2 py-1">
          <option value="single">单角色深入分析</option><option value="parallel">双角色复核（实验）</option>
        </select>
        <Button size="sm" variant="outline" disabled={busy} onClick={() => void submit(() =>
          api.deepenFaultAnalysis(resultId, analysis.revision, mode === "rules" ? "single" : mode))}><Search size={15} />深入分析</Button>
      </div>}
      {!!analysis.history?.length && <details className="text-xs"><summary>历史诊断（{analysis.history.length}）</summary>
        {analysis.history.map(item => <p key={item.revision} className="mt-2 break-words">r{item.revision} ·
          {item.analysis.finding?.title ?? categories[item.analysis.finding?.category ?? "unknown"]} · {item.analysis.finding?.hypothesis}</p>)}
      </details>}
    </>}
  </section>;
}
