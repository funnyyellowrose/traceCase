import { useEffect, useState } from "react";
import { GitFork, Square } from "lucide-react";
import { api, type ParallelReview } from "../lib/api";
import { Button } from "./ui";

const statuses: Record<string, string> = {
  running: "复核中", completed: "已完成", cancelled: "已取消", timeout: "超时",
  failed: "调用失败", invalid: "结论未通过证据校验", interrupted: "复核中断",
};
const categories: Record<string, string> = { assertion: "断言未通过", execution: "执行环节异常", unknown: "证据不足" };
const agreement: Record<string, string> = {
  agreement: "两角色一致", partial: "仅部分结论可用", disagreement: "角色结论存在分歧", insufficient: "无可确认结论",
};

export function ParallelReviewPanel({ resultId }: { resultId: number }) {
  const [value, setValue] = useState<ParallelReview | null>();
  const [starting, setStarting] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [error, setError] = useState("");
  const running = value?.status === "running";
  useEffect(() => {
    let active = true;
    const refresh = async () => {
      try { const next = await api.getParallelReview(resultId); if (active) setValue(next); }
      catch (e) { if (active) setError(String(e)); }
    };
    void refresh();
    const timer = starting || running ? setInterval(refresh, 1000) : undefined;
    return () => { active = false; clearInterval(timer); };
  }, [resultId, starting, running]);
  return <section aria-label="双角色复核" className="mb-4 space-y-2 border-t border-[var(--line)] pt-3 text-sm">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h2 className="font-semibold">双角色复核</h2>
      {value === null && <Button size="sm" variant="outline" disabled={starting} onClick={async () => {
        setStarting(true); setError("");
        try { setValue(await api.startParallelReview(resultId)); }
        catch (e) { setError(String(e)); }
        finally { setStarting(false); }
      }}><GitFork size={15} />{starting ? "提交中…" : "开始复核"}</Button>}
      {running && <Button size="sm" variant="outline" disabled={cancelling} onClick={async () => {
        setCancelling(true); setError("");
        try { setValue(await api.cancelParallelReview(resultId)); }
        catch (e) { setError(String(e)); }
        finally { setCancelling(false); }
      }}><Square size={14} />取消复核</Button>}
    </div>
    {error && <p role="alert" className="break-words text-xs text-red-600">{error}</p>}
    {value === undefined && !error && <p className="text-xs text-ink-500">加载中…</p>}
    {value && <p className="text-xs text-ink-500">{statuses[value.status]}
      {value.summary && ` · ${agreement[value.summary.agreement]} · ${categories[value.summary.category]}`}</p>}
    {value?.roles?.map(role => <div key={role.role} className="border-t border-[var(--line)] py-2">
      <p className="font-medium">{role.role === "business" ? "业务与断言" : "执行与基础设施"}</p>
      <p className="text-xs text-ink-500">{role.finding ? categories[role.finding.category] : statuses[role.status]} · {(role.latency_ms / 1000).toFixed(1)} 秒</p>
      {!!role.finding?.references.length && <p className="break-all text-xs text-ink-500">依据：{role.finding.references.map(id =>
        String(value.facts.find(fact => fact.id === id)?.value ?? id)).join("、")}</p>}
    </div>)}
  </section>;
}
