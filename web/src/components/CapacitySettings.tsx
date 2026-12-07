import { useEffect, useState } from "react";
import { Save, Loader2 } from "lucide-react";
import { Button } from "./ui";

type Status = {
  enabled: boolean; target: number | null; effective: number | null; draining: boolean;
  revision: number | null; used?: number; quarantined?: number; model_capacity?: number;
  model_quota_enabled?: boolean; project_capacity?: number | null;
  history: { kind: string; target: number; effective: number; at: string; revision: number }[];
};

export function CapacitySettings() {
  const [status, setStatus] = useState<Status | null>(null);
  const [target, setTarget] = useState(2);
  const [dirty, setDirty] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => {
    let active = true;
    const load = async () => {
      try {
        const response = await fetch("/api/admin/capacity");
        if (!response.ok) throw new Error("容量状态读取失败");
        const value: Status = await response.json();
        if (active) { setStatus(value); setError(""); }
      } catch (e) { if (active) setError(String(e)); }
    };
    void load();
    const timer = setInterval(load, 3000);
    return () => { active = false; clearInterval(timer); };
  }, []);
  useEffect(() => { if (!dirty && status?.target) setTarget(status.target); }, [status?.target, dirty]);
  const save = async () => {
    setBusy(true); setError("");
    try {
      const response = await fetch("/api/admin/capacity", {
        method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ target, revision: status?.revision }),
      });
      if (!response.ok) throw new Error(response.status === 409 ? "配置已更新，请等待刷新后重试" : "容量保存失败");
      setStatus(await response.json()); setDirty(false);
    } catch (e) { setError(String(e)); } finally { setBusy(false); }
  };
  return <section className="max-w-2xl border-y border-[var(--line)] py-4 text-sm">
    <h2 className="font-medium">运行容量</h2>
    {error && <p role="alert" className="mt-2 text-red-600">{error}</p>}
    {!status ? <p className="mt-2 text-ink-500">读取中…</p> : !status.enabled ?
      <p className="mt-2 text-ink-500">未启用</p> : <>
      <dl className="mt-3 grid grid-cols-2 gap-3 sm:grid-cols-4">
        {[["目标容量", status.target], ["生效容量", status.effective], ["占用 / 隔离", `${status.used} / ${status.quarantined}`],
          ["调整状态", status.draining ? "等待排空" : "已生效"]].map(([label, value]) =>
          <div key={label}><dt className="text-xs text-ink-500">{label}</dt><dd className="mt-1">{value}</dd></div>)}
      </dl>
      <div className="mt-4 flex flex-wrap items-end gap-3">
        <label className="flex flex-col gap-1 text-xs text-ink-500">目标浏览器数
          <input aria-label="目标浏览器数" type="number" min={1} max={10000} value={target} disabled={busy}
            onChange={e => { setTarget(Number(e.target.value)); setDirty(true); }}
            className="h-9 w-28 rounded border border-[var(--line)] bg-[var(--bg)] px-2 text-sm text-ink-900" />
        </label>
        <Button onClick={() => void save()} disabled={busy || !Number.isInteger(target) || target < 1 || target > 10000 || target === status.target}>
          {busy ? <Loader2 size={16} className="animate-spin" /> : <Save size={16} />}保存
        </Button>
        <span className="text-xs text-ink-500">默认模型额度：{status.model_quota_enabled ? status.model_capacity : "未启用"}
          {status.project_capacity != null && ` · 单项目调度额度：${status.project_capacity}`}</span>
      </div>
      {status.history.length > 0 && <details className="mt-4 text-xs text-ink-500">
        <summary className="cursor-pointer">变更记录</summary>
        <ul className="mt-2 space-y-2">{[...status.history].reverse().map((h, i) =>
          <li key={i} className="break-words">{new Date(h.at).toLocaleString()} · v{h.revision} ·
            {{ initialized: "初始化", requested: "已保存", applied: "已生效" }[h.kind] || h.kind} · {h.target} / {h.effective}</li>)}</ul>
      </details>}
    </>}
  </section>;
}
