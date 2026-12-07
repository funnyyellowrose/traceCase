import { useEffect, useRef, useState } from "react";
import { RefreshCw } from "lucide-react";
import { deliveryRequest } from "../lib/delivery";

type Matrix = { denominator: number; linked: number; semantic_covered: number; critical_denominator: number; critical_semantic_covered: number; rules: { version_id: string; title: string; status: string; critical: boolean; obligations: { id: string; text: string; candidate_cases: string[]; reviewed_cases: string[] }[] }[] };
export function SemanticCoveragePanel({ base, revision }: { base: string; revision: string }) {
  const [matrix, setMatrix] = useState<Matrix | null>(null), [error, setError] = useState("");
  const generation = useRef(0);
  async function refresh() { const current = ++generation.current; try { const value = await deliveryRequest<Matrix>(`${base}/semantic-coverage`); if (current === generation.current) { setMatrix(value); setError(""); } } catch (e) { if (current === generation.current) setError((e as Error).message); } }
  useEffect(() => { setMatrix(null); void refresh(); return () => { generation.current++; }; }, [base, revision]);
  const states: Record<string, string> = { covered: "语义覆盖已审核", partial: "部分覆盖", uncovered: "尚未覆盖", unmodeled: "条款未建模" };
  return <section className="min-w-0 space-y-3 border-y border-[var(--line)] py-4"><div className="flex items-center justify-between gap-3"><h2 className="text-base font-semibold">规则语义覆盖</h2><button type="button" aria-label="刷新语义覆盖" title="刷新语义覆盖" onClick={() => void refresh()} className="grid h-9 w-9 shrink-0 place-items-center rounded border border-[var(--line)]"><RefreshCw size={16} /></button></div>
    {error && <p role="alert" className="break-words text-sm text-red-600">{error}</p>}
    {matrix && <><dl className="grid grid-cols-2 gap-3 text-sm sm:grid-cols-3">{[["规则关联", matrix.linked, matrix.denominator], ["已审核语义覆盖", matrix.semantic_covered, matrix.denominator], ["关键规则语义覆盖", matrix.critical_semantic_covered, matrix.critical_denominator]].map(([label, n, d]) => <div key={label}><dt className="text-xs text-ink-500">{label}</dt><dd className="mt-1 font-medium">{n} / {d}</dd></div>)}</dl>
      {matrix.rules.map(rule => <details key={rule.version_id} className="min-w-0 border-t border-[var(--line)] py-2"><summary className="cursor-pointer break-words text-sm">{rule.title}{rule.critical ? " · 关键" : ""} · {states[rule.status]}</summary><div className="mt-2 space-y-2">{rule.obligations.map(item => <div key={item.id} className="min-w-0 border-l-2 border-[var(--line)] pl-3 text-sm"><p className="break-words">{item.id} · {item.text}</p><p className="text-xs text-ink-500">候选 {item.candidate_cases.length} · 当前已审 {item.reviewed_cases.length}</p></div>)}</div></details>)}</>}
  </section>;
}
