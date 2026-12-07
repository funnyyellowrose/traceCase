import { useEffect, useRef, useState } from "react";
import { ArchiveRestore, DatabaseBackup, RefreshCw, Save, Trash2 } from "lucide-react";
import { useAuth } from "../lib/auth";
import { deliveryRequest as request, deliveryPost as post } from "../lib/delivery";

const control = "w-full min-w-0 rounded border border-[var(--line)] bg-[var(--panel)] px-3 py-2 text-sm";
const button = "inline-flex min-h-9 items-center justify-center gap-2 rounded border border-[var(--line)] px-3 py-2 text-sm disabled:opacity-40";
type Policy = { enabled: boolean; interval_s: number; keep: number; drain_s: number; revision: number };
type Status = { policy: Policy; supervisor_online: boolean; maintenance: boolean; permanent_delete_enabled: boolean; workers: { name: string; pid: number; alive: boolean; slots: number }[]; retention: { fingerprint: string; remove: string[]; inventory: { id: string; state: string; created_at?: string; bytes?: number }[] }; jobs: { id: string; action: string; state: string; code?: string; result?: { snapshot?: string; target?: string }; created_at: string }[] };
type Quota = Record<string, number | boolean>;
const fields: [string, string, number, number][] = [["global_limit", "总并行上限", 1, 10000], ["project_limit", "项目并行上限", 1, 10000], ["browser_limit", "浏览器上限", 0, 10000], ["backlog_limit", "积压上限", 1, 100000], ["model_limit", "模型并行上限", 1, 10000], ["model_rpm", "每分钟模型调用", 1, 100000], ["model_token_limit", "在途 Token 上限", 1, 1000000000], ["batch_limit", "单批用例上限", 1, 100000], ["collaboration_limit", "在线协作上限", 1, 100000]];
const states: Record<string, string> = { queued: "待处理", running: "处理中", completed: "已完成", failed: "失败", interrupted: "中断待核对", verified: "校验通过", invalid: "校验失败", incomplete: "未完成" };

export function OperationsPanel({ base }: { base: string }) {
  const { user } = useAuth();
  const [data, setData] = useState<Status | null>(null);
  const [policy, setPolicy] = useState<Policy | null>(null);
  const [quota, setQuota] = useState<Quota | null>(null);
  const revision = useRef<number | null>(null);
  const refreshSequence = useRef(0);
  const replacingDrafts = useRef(false);
  const [snapshot, setSnapshot] = useState("");
  const [target, setTarget] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const refresh = async (replaceDrafts = false) => {
    if (replacingDrafts.current && !replaceDrafts) return;
    if (replaceDrafts) replacingDrafts.current = true;
    const sequence = ++refreshSequence.current;
    try {
    const [operations, queue] = await Promise.all([request<Status>("/api/admin/operations"), request<{ configuration: Quota; revision: number }>(`${base}/queue`)]);
    if (sequence !== refreshSequence.current) return;
    setData(operations); setPolicy(p => replaceDrafts ? operations.policy : p ?? operations.policy); setQuota(q => replaceDrafts ? queue.configuration : q ?? queue.configuration);
    if (replaceDrafts) revision.current = queue.revision;
    else revision.current ??= queue.revision;
    } finally {
      if (replaceDrafts) replacingDrafts.current = false;
    }
  };
  useEffect(() => {
    if (!user?.is_admin) return;
    let mounted = true;
    let pending = false;
    const load = async () => { if (pending) return; pending = true; try { if (mounted) await refresh(); } catch { if (mounted) setError("运营状态暂不可用，请稍后刷新"); } finally { pending = false; } };
    void load(); const timer = setInterval(load, 5000);
    return () => { mounted = false; clearInterval(timer); };
  }, [base, user?.is_admin]);
  const act = async (operation: () => Promise<unknown>) => {
    setBusy(true); setError(""); try { await operation(); await refresh(); } catch (e) { setError((e as Error).message); } finally { setBusy(false); }
  };
  if (!user?.is_admin) return <p className="text-sm text-ink-500">需要管理员权限</p>;
  return <div className="space-y-6">
    <header className="flex flex-wrap items-center justify-between gap-3"><h2 className="text-lg font-medium">运营管理</h2><button title="刷新运营状态" aria-label="刷新运营状态" className={button} disabled={busy} onClick={() => { void act(() => refresh(true)); }}><RefreshCw size={16} /></button></header>
    {error && <p role="alert" className="break-words text-sm text-red-600">{error}</p>}
    {data && <>
      <div className="flex flex-wrap gap-4 text-sm text-ink-500">{data.workers.map(worker => <span key={worker.name}>{worker.name === "browser" ? "浏览器 Worker" : "生成 Worker"} · {worker.alive ? "在线" : "离线"} · {worker.slots} 槽 · PID {worker.pid}</span>)}</div>
      <dl className="grid grid-cols-2 gap-3 border-y border-[var(--line)] py-4 sm:grid-cols-4">{[["备份调度", data.supervisor_online ? "在线" : "离线"], ["维护窗口", data.maintenance ? "维护中" : "无"], ["永久删除", data.permanent_delete_enabled ? "已启用（仅离线沙箱）" : "关闭"], ["备份位置", "同盘，非异地保护"]].map(([label, value]) => <div key={label}><dt className="text-xs text-ink-500">{label}</dt><dd className="mt-1 break-words text-sm">{value}</dd></div>)}</dl>
      {policy && <form className="space-y-3" onSubmit={e => { e.preventDefault(); void act(async () => { await request("/api/admin/operations/policy", { method: "PUT", body: JSON.stringify({ ...policy, expected_revision: policy.revision, revision: undefined }) }); await refresh(true); }); }}>
        <h3 className="text-sm font-medium">备份策略</h3><div className="grid grid-cols-2 gap-3 sm:grid-cols-3">{([["interval_s", "备份间隔（秒）", 60, 2592000], ["keep", "保留快照数", 1, 3650], ["drain_s", "排空等待（秒）", 1, 300]] as const).map(([key, label, min, max]) => <label key={key} className="space-y-1 text-sm">{label}<input aria-label={label} className={control} type="number" min={min} max={max} required value={policy[key]} onChange={e => setPolicy({ ...policy, [key]: Number(e.target.value) })} /></label>)}</div>
        <label className="flex gap-2 text-sm"><input type="checkbox" checked={policy.enabled} onChange={e => setPolicy({ ...policy, enabled: e.target.checked })} />自动备份</label><button className={button} disabled={busy}><Save size={15} />保存备份策略</button>
      </form>}
      <section className="space-y-3 border-y border-[var(--line)] py-4"><div className="flex flex-wrap items-center justify-between gap-3"><h3 className="text-sm font-medium">一致快照</h3><button className={button} disabled={busy || !data.supervisor_online} onClick={() => void act(() => post("/api/admin/operations/jobs", { action: "backup" }))}><DatabaseBackup size={15} />立即备份</button></div>
        {data.retention.inventory.map(item => <div key={item.id} className="flex flex-wrap justify-between gap-2 border-b border-[var(--line)] py-2 text-sm"><span className="min-w-0 break-all">{item.id}</span><span>{states[item.state] ?? item.state}{item.bytes != null && ` · ${(item.bytes / 1048576).toFixed(1)} MB`}</span></div>)}
        {!data.retention.inventory.length && <p className="text-sm text-ink-500">暂无快照</p>}
        <details><summary className="cursor-pointer text-sm">保留清理预览 · {data.retention.remove.length} 项</summary><div className="space-y-3 py-3"><p className="break-all text-sm">{data.retention.remove.join("、") || "无待清理快照"}</p><button className={button} disabled={busy || !data.retention.remove.length} onClick={() => void act(() => post("/api/admin/operations/jobs", { action: "prune", fingerprint: data.retention.fingerprint }))}><Trash2 size={15} />清理预览内快照</button></div></details>
      </section>
      <form className="space-y-3" onSubmit={e => { e.preventDefault(); void act(() => post("/api/admin/operations/jobs", { action: "restore", snapshot_id: snapshot, target_name: target })); }}><h3 className="text-sm font-medium">隔离还原</h3><div className="grid gap-3 sm:grid-cols-2"><label className="space-y-1 text-sm">还原快照<select aria-label="还原快照" className={control} value={snapshot} required onChange={e => setSnapshot(e.target.value)}><option value="">选择快照</option>{data.retention.inventory.filter(s => s.state === "verified").map(s => <option key={s.id} value={s.id}>{s.id}</option>)}</select></label><label className="space-y-1 text-sm">新还原目录名称<input aria-label="新还原目录名称" className={control} required pattern="[a-zA-Z0-9][a-zA-Z0-9_-]{0,99}" value={target} onChange={e => setTarget(e.target.value)} /></label></div><button className={button} disabled={busy || !snapshot || !target}><ArchiveRestore size={15} />还原到新目录</button></form>
      <section className="space-y-2 border-y border-[var(--line)] py-4"><h3 className="text-sm font-medium">维护记录</h3>{data.jobs.map(job => <div key={job.id} className="space-y-1 border-b border-[var(--line)] py-2 text-sm"><p>{({ backup: "一致备份", restore: "隔离还原", prune: "快照清理" }[job.action] ?? job.action)} · {states[job.state] ?? job.state} · {new Date(job.created_at).toLocaleString()}</p>{job.code && <p className="break-all text-red-600">{job.code}</p>}{job.result && <p className="break-all text-ink-500">{job.result.snapshot ?? job.result.target}</p>}</div>)}{!data.jobs.length && <p className="text-sm text-ink-500">暂无维护任务</p>}</section>
    </>}
    {quota && <form className="space-y-3" onSubmit={e => { e.preventDefault(); void act(async () => { await post(`${base}/queue/configuration`, { ...quota, expected_revision: revision.current }); await refresh(true); }); }}><h3 className="text-sm font-medium">全局数值配额</h3><div className="grid grid-cols-2 gap-3 sm:grid-cols-3">{fields.map(([key, label, min, max]) => <label key={key} className="space-y-1 text-sm">{label}<input aria-label={label} className={control} type="number" min={min} max={max} required value={Number(quota[key])} onChange={e => setQuota({ ...quota, [key]: Number(e.target.value) })} /></label>)}</div><label className="flex gap-2 text-sm"><input type="checkbox" checked={Boolean(quota.paused)} onChange={e => setQuota({ ...quota, paused: e.target.checked })} />暂停新投递与领取</label><button className={button} disabled={busy}><Save size={15} />保存全局配额</button></form>}
  </div>;
}
