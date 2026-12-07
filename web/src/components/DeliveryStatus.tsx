import { useEffect, useState } from "react";

type Status = {
  enabled: boolean; managed: boolean; submission_id: string | null;
  mode: string; pending: number; running: number; quarantined: number;
};

export function DeliveryStatus({ runId }: { runId?: number }) {
  const [status, setStatus] = useState<Status | null>(null);
  const [error, setError] = useState(false);
  useEffect(() => {
    let active = true;
    const load = async () => {
      try {
        const response = await fetch(runId === undefined ? "/api/admin/outbox" : `/api/runs/${runId}/delivery`);
        if (!response.ok) throw new Error();
        const value = await response.json();
        if (active) { setStatus(value); setError(false); }
      } catch { if (active) setError(true); }
    };
    void load();
    const timer = setInterval(load, 2000);
    return () => { active = false; clearInterval(timer); };
  }, [runId]);
  if (!error && (!status || (runId !== undefined && !status.managed))) return null;
  return <section className="border-y border-[var(--line)] py-4 text-sm">
    <h2 className="font-medium">任务提交与投递</h2>
    {error ? <p role="status" className="mt-2 text-ink-500">投递状态暂时不可用。</p> : status && <>
      <dl className="mt-3 grid grid-cols-2 gap-3 sm:grid-cols-4">
        {[["状态", status.enabled ? "已启用" : "未启用"], ["待执行", status.pending],
          ["执行中", status.running], ["中断待核验", status.quarantined]].map(([label, value]) =>
          <div key={label}><dt className="text-xs text-ink-500">{label}</dt><dd className="mt-1">{value}</dd></div>)}
      </dl>
      {status.submission_id && <p className="mt-3 break-all text-xs text-ink-500">提交编号：{status.submission_id}</p>}
      {status.quarantined > 0 && <p role="status" className="mt-3 text-amber-700">有执行中断的任务，需要核验已有操作。</p>}
    </>}
  </section>;
}
