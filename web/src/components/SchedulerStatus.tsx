import { useEffect, useState } from "react";
import { api, type QueueStatus } from "../lib/api";

export function SchedulerStatus({ runId }: { runId?: number }) {
  const [status, setStatus] = useState<QueueStatus | null>(null);
  const [error, setError] = useState(false);
  useEffect(() => {
    let active = true;
    const load = async () => {
      try {
        const value = await api.getQueueStatus(runId);
        if (active) { setStatus(value); setError(false); }
      } catch { if (active) setError(true); }
    };
    void load();
    const timer = setInterval(load, 2000);
    return () => { active = false; clearInterval(timer); };
  }, [runId]);
  if (!error && (!status || (runId !== undefined && !status.managed))) return null;
  return <section className="border-y border-[var(--line)] py-4 text-sm">
    <h2 className="font-medium">项目调度队列</h2>
    {error ? <p role="status" className="mt-2 text-ink-500">队列状态暂时不可用。</p> : status && <>
      <dl className="mt-3 grid grid-cols-2 gap-3 sm:grid-cols-4">
        {[["状态", status.enabled ? "已启用" : "未启用"], ["等待执行", status.queued],
          ["执行中", status.running], ["隔离待核验", status.quarantined],
          ["最长等待", `${Math.round(status.oldest_wait_s)} 秒`], ["全局执行上限", status.capacity],
          ["单项目执行上限", status.project_capacity], ["排队超时", `${status.queue_timeout_s} 秒`]
        ].map(([label, value]) => <div key={label}><dt className="text-xs text-ink-500">{label}</dt>
          <dd className="mt-1">{value}</dd></div>)}
      </dl>
      {status.quarantined > 0 && <p role="status" className="mt-3 text-amber-700">有中断任务占用隔离额度，需要管理员核验。</p>}
    </>}
  </section>;
}
