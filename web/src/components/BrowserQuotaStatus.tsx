import { useEffect, useState } from "react";

export function BrowserQuotaStatus() {
  const [status, setStatus] = useState<{ enabled: boolean; capacity: number; used: number; quarantined: number } | null>(null);
  const [error, setError] = useState(false);
  useEffect(() => {
    let active = true;
    const load = async () => {
      try {
        const response = await fetch("/api/admin/browser-quota");
        if (!response.ok) throw new Error();
        const value = await response.json();
        if (active) { setStatus(value); setError(false); }
      } catch { if (active) setError(true); }
    };
    void load();
    const timer = setInterval(load, 5000);
    return () => { active = false; clearInterval(timer); };
  }, []);
  return <section className="max-w-2xl border-y border-[var(--line)] py-4 text-sm">
    <h2 className="font-medium">集群浏览器额度</h2>
    {error ? <p role="status" className="mt-2 text-ink-500">额度状态暂时不可用。</p> : status ?
      <dl className="mt-3 grid grid-cols-2 gap-3 sm:grid-cols-4">
        {[ ["状态", status.enabled ? "已启用" : "未启用"], ["共享上限", status.capacity],
          ["已占用", status.used], ["隔离待核验", status.quarantined] ].map(([label, value]) =>
          <div key={label}><dt className="text-xs text-ink-500">{label}</dt><dd className="mt-1">{value}</dd></div>)}
      </dl> : <p className="mt-2 text-ink-500">正在读取额度…</p>}
  </section>;
}
