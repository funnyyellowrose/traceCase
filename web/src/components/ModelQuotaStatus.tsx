import { useEffect, useState } from "react";

export function ModelQuotaStatus() {
  const [status, setStatus] = useState<{ enabled: boolean; current_capacity: number; used: number; quarantined: number; wait_s: number } | null>(null);
  const [error, setError] = useState(false);
  useEffect(() => {
    let active = true;
    const load = async () => {
      try {
        const response = await fetch("/api/admin/model-quota");
        if (!response.ok) throw new Error();
        const value = await response.json();
        if (active) { setStatus(value); setError(false); }
      } catch { if (active) setError(true); }
    };
    void load();
    const timer = setInterval(load, 3000);
    return () => { active = false; clearInterval(timer); };
  }, []);
  return <section className="border-y border-[var(--line)] py-4 text-sm">
    <h2 className="font-medium">模型请求额度</h2>
    {error ? <p role="status" className="mt-2 text-ink-500">模型额度状态暂时不可用。</p> : status ? <>
      <dl className="mt-3 grid grid-cols-2 gap-3 sm:grid-cols-3">
        {[["状态", status.enabled ? "已启用" : "未启用"], ["当前端点上限", status.current_capacity],
          ["全部端点占用", status.used], ["隔离待核验", status.quarantined],
          ["最长排队", `${status.wait_s} 秒`]].map(([label, value]) => <div key={label}>
            <dt className="text-xs text-ink-500">{label}</dt><dd className="mt-1">{value}</dd></div>)}
      </dl>
      {status.quarantined > 0 && <p role="status" className="mt-3 text-amber-700">存在未确认结束的模型请求，需要管理员核验。</p>}
    </> : <p className="mt-2 text-ink-500">正在读取模型额度…</p>}
  </section>;
}
