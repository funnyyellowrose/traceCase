import { useCallback, useEffect, useState } from "react";
import { Button, Checkbox, Input } from "./ui";

type Case = { id: string; run_id: number; case_id: number; state: string; reason: string | null;
  resolution: { note: string } | null };
type Status = { enabled: boolean; state: string | null; poll_s: number; cleanup_s: number; cases: Case[] };
const labels: Record<string, string> = {
  requested: "取消处理中", completed: "取消清理完成", stopping: "正在停止", active: "执行中",
  cancelled: "已停止", quarantined: "清理待核验",
};

export function CancellationStatus({ runId }: { runId?: number }) {
  const [status, setStatus] = useState<Status | null>(null);
  const [loadError, setLoadError] = useState(false);
  const [actionError, setActionError] = useState(false);
  const [selected, setSelected] = useState<string | null>(null);
  const [stopped, setStopped] = useState(false);
  const [reviewed, setReviewed] = useState(false);
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const load = useCallback(async () => {
    try {
      const r = await fetch(runId === undefined ? "/api/admin/cancellation" : `/api/runs/${runId}/cancellation`);
      if (!r.ok) throw new Error();
      setStatus(await r.json()); setLoadError(false);
    } catch { setLoadError(true); }
  }, [runId]);
  useEffect(() => {
    void load();
    const interval = setInterval(load, 1000);
    return () => clearInterval(interval);
  }, [load]);
  const resolve = async (id: string) => {
    setBusy(true); setActionError(false);
    try {
      const r = await fetch(`/api/admin/cancellation/${id}/resolve`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ confirm_processes_stopped: stopped,
          confirm_effects_reviewed: reviewed, note }),
      });
      if (!r.ok) throw new Error();
      setSelected(null); setStopped(false); setReviewed(false); setNote("");
      await load();
    } catch { setActionError(true); }
    finally { setBusy(false); }
  };
  if (runId !== undefined && status && !status.state && !status.cases.some(x => x.state === "quarantined")) return null;
  if (!status && !loadError) return null;
  return <section className="border-y border-[var(--line)] py-4 text-sm">
    <h2 className="font-medium">取消与资源清理</h2>
    {loadError && <p role="status" className="mt-2 text-ink-500">取消状态暂时不可用。</p>}
    {status && <>
      <p className="mt-2 text-ink-500">{status.state ? labels[status.state] : status.enabled ? "已启用" : "未启用"}</p>
      {status.state === "requested" && <p className="mt-2">取消请求已保存，正在停止执行并清理资源。</p>}
      {status.state === "completed" && <p className="mt-2 text-ink-500">已停止的操作不会自动回滚网站数据。</p>}
      <div className="divide-y divide-[var(--line)]">
        {status.cases.filter(x => x.state === "quarantined" || x.state === "stopping" || x.resolution).map(x =>
          <div key={x.id} className="space-y-2 py-3">
            <p>运行 #{x.run_id} / 用例 #{x.case_id} · {labels[x.state] ?? x.state}</p>
            {x.reason && x.state === "quarantined" && <p className="break-words text-xs text-amber-700">{x.reason}</p>}
            {x.resolution && <p className="break-words text-xs text-ink-500">核验记录：{x.resolution.note}</p>}
            {x.state === "quarantined" && (runId === undefined ? <Button variant="outline" onClick={() => {
              setSelected(x.id); setStopped(false); setReviewed(false); setNote(""); setActionError(false);
            }}>核验取消清理</Button> : <p className="text-amber-700">请由管理员核验旧进程、浏览器及隔离占用。</p>)}
            {selected === x.id && <div className="space-y-3">
              <label className="flex items-start gap-2"><Checkbox checked={stopped} onChange={e => setStopped(e.target.checked)} />已停止旧执行、浏览器及本地请求</label>
              <label className="flex items-start gap-2"><Checkbox checked={reviewed} onChange={e => setReviewed(e.target.checked)} />已核验业务副作用与隔离资源</label>
              <Input aria-label="取消核验记录" placeholder="核验记录" value={note} maxLength={500} onChange={e => setNote(e.target.value)} />
              <Button disabled={busy || !stopped || !reviewed || !note.trim()} onClick={() => resolve(x.id)}>确认清理并关闭</Button>
              {actionError && <p role="alert" className="text-red-700">处置未完成，请刷新并核对执行身份。</p>}
            </div>}
          </div>)}
      </div>
    </>}
  </section>;
}
