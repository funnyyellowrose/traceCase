import { useEffect, useState } from "react";

export function AccountLeaseStatus() {
  const [status, setStatus] = useState<{ enabled: boolean; used: number; quarantined: number } | null>(null);
  const [error, setError] = useState(false);
  useEffect(() => {
    let active = true;
    const load = async () => {
      try {
        const response = await fetch("/api/admin/account-leases");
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
    <h2 className="font-medium">账号互斥租约</h2>
    {error ? <p role="status" className="mt-2 text-ink-500">账号租约状态暂时不可用。</p> : status ? <>
      <dl className="mt-3 grid grid-cols-2 gap-3 sm:grid-cols-3">
        {[["状态", status.enabled ? "已启用" : "未启用"], ["占用账号", status.used],
          ["隔离待核验", status.quarantined]].map(([label, value]) => <div key={label}>
            <dt className="text-xs text-ink-500">{label}</dt><dd className="mt-1">{value}</dd></div>)}
      </dl>
      {status.quarantined > 0 && <p role="status" className="mt-3 text-amber-700">存在账号隔离占用，需要管理员核验旧浏览器已退出。</p>}
    </> : <p className="mt-2 text-ink-500">正在读取账号租约…</p>}
  </section>;
}
