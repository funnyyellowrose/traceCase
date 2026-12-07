import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { Button, Checkbox, Input } from "./ui";

type Execution = {
  id: string; run_id: number; case_id: number; state: string; safety: string;
  project_id: number | null; retry_allowed: boolean;
  reason: string | null; retry_run_id: number | null;
  resolution: { note: string; action: string } | null;
};
type Status = { enabled: boolean; ttl_s: number; executions: Execution[] };

export function RecoveryStatus({ runId }: { runId?: number }) {
  const [status, setStatus] = useState<Status | null>(null);
  const [error, setError] = useState("");
  const [loadError, setLoadError] = useState(false);
  const [selected, setSelected] = useState<string | null>(null);
  const [stopped, setStopped] = useState(false);
  const [reviewed, setReviewed] = useState(false);
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const load = useCallback(async () => {
    try {
      const r = await fetch(runId === undefined ? "/api/admin/recovery" : `/api/runs/${runId}/recovery`);
      if (!r.ok) throw new Error();
      setStatus(await r.json());
      setLoadError(false);
    } catch { setLoadError(true); }
  }, [runId]);
  useEffect(() => {
    void load();
    const timer = setInterval(load, 2000);
    return () => clearInterval(timer);
  }, [load]);
  const decide = async (action: string) => {
    setBusy(true); setError("");
    try {
      const r = await fetch(`/api/admin/recovery/${selected}/decision`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action, confirm_processes_stopped: stopped,
          confirm_effects_reviewed: reviewed, note }),
      });
      if (!r.ok) throw new Error();
      setSelected(null); setStopped(false); setReviewed(false); setNote("");
      await load();
    } catch { setError("处置未完成。请刷新并核对状态、只读声明和恢复次数。"); }
    finally { setBusy(false); }
  };
  if (!status && !error && !loadError) return null;
  if (runId !== undefined && status && !status.executions.length) return null;
  return <section className="border-y border-[var(--line)] py-4 text-sm">
    <h2 className="font-medium">Worker 故障恢复</h2>
    {status && <p className="mt-2 text-ink-500">{status.enabled ? "已启用" : "未启用"} · 心跳期限 {status.ttl_s} 秒 · 待核验 {status.executions.filter(x => x.state === "review").length}</p>}
    {error && <p role="alert" className="mt-2 text-red-700">{error}</p>}
    {loadError && <p role="status" className="mt-2 text-ink-500">故障恢复状态暂时不可用。</p>}
    <div className="divide-y divide-[var(--line)]">
      {status?.executions.map(x => <div key={x.id} className="py-3">
        <p className="break-words">运行 #{x.run_id} / 用例 #{x.case_id} · {({active:"执行中",review:"待核验",resolved:"已处置",completed:"已完成"} as Record<string,string>)[x.state] ?? x.state}</p>
        <p className="mt-1 break-words text-xs text-ink-500">{x.safety === "read_only" ? "已声明只读" : "有写入或不确定"}{x.reason ? ` · ${x.reason}` : ""}</p>
        {x.project_id && <p className="mt-1 text-xs"><Link className="underline" to={`/projects/${x.project_id}/runs/${x.run_id}`}>原运行 #{x.run_id}</Link>
          {x.retry_run_id && <> · <Link className="underline" to={`/projects/${x.project_id}/runs/${x.retry_run_id}`}>恢复运行 #{x.retry_run_id}</Link></>}</p>}
        {x.resolution && <p className="mt-1 break-words text-xs">处置记录：{x.resolution.note}</p>}
        {x.state === "review" && (runId !== undefined ?
          <Link className="mt-2 inline-block underline" to="/admin/settings">管理员处置</Link> :
          <Button variant="outline" className="mt-2" onClick={() => {
            setSelected(x.id); setStopped(false); setReviewed(false); setNote(""); setError("");
          }}>核验处置</Button>)}
        {selected === x.id && <div className="mt-3 space-y-3">
          <label className="flex items-start gap-2"><Checkbox checked={stopped} onChange={e => setStopped(e.target.checked)} />已停止旧 Worker、执行子任务及浏览器</label>
          <label className="flex items-start gap-2"><Checkbox checked={reviewed} onChange={e => setReviewed(e.target.checked)} />已核验网站操作与资源隔离占用</label>
          <Input aria-label="核验记录" placeholder="核验记录" value={note} maxLength={500} onChange={e => setNote(e.target.value)} />
          <div className="flex flex-wrap gap-2">
            <Button variant="outline" disabled={busy || !stopped || !reviewed || !note.trim()} onClick={() => decide("close")}>关闭中断任务</Button>
            {x.retry_allowed && <Button disabled={busy || !stopped || !reviewed || !note.trim()} onClick={() => decide("retry_read_only")}>创建只读恢复运行</Button>}
          </div>
        </div>}
      </div>)}
    </div>
  </section>;
}
