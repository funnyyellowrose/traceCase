import { useEffect, useRef, useState } from "react";
import { ArchiveRestore, Eye, Play, RefreshCw, Save, Square, Trash2 } from "lucide-react";
import { useAuth } from "../lib/auth";
import { deliveryPost as post, deliveryRequest as request, type AssetVersion, type Workflow } from "../lib/delivery";

const input = "w-full min-w-0 rounded border border-[var(--line)] bg-[var(--panel)] px-3 py-2 text-sm";
const button = "inline-flex min-h-9 items-center justify-center gap-2 rounded border border-[var(--line)] px-3 py-2 text-sm disabled:opacity-40";
type Preview = { kind: string; object_key: string; title: string; references: unknown[]; protections: string[]; purge_blockers: string[]; retention_revision: number; soft_delete_allowed: boolean };
type Recycled = Preview & { id: string; revision: number; deleted_at: string; retain_until: string; cleanup_due: boolean; reason: string };
const protections: Record<string, string> = { REFERENCED_HISTORY: "保留历史引用", FAILED_OR_UNCERTAIN_EVIDENCE: "失败或待核验证据", OPEN_DEFECT_EVIDENCE: "未关闭缺陷证据", ACTIVE_RUN: "运行尚未结束", PROJECT_HAS_UNKNOWN_ACTIONS: "存在结果不明的动作", SHARED_OR_RETAINED_ARTIFACT: "附件仍有引用", EVIDENCE_REFERENCE_MUST_BE_RELEASED: "证据引用尚未解除" };

export function LifecyclePanel({ base, assets, editable, onChanged }: { base: string; assets: AssetVersion[]; editable: boolean; onChanged: () => Promise<void> }) {
  const [items, setItems] = useState<Recycled[]>([]);
  const [kind, setKind] = useState("asset");
  const [objectKey, setObjectKey] = useState("");
  const [reason, setReason] = useState("");
  const [preview, setPreview] = useState<Preview | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const refresh = async () => setItems((await request<{ items: Recycled[] }>(`${base}/recycle-bin`)).items);
  useEffect(() => { refresh().catch(e => setError(e.message)); }, [base]);
  const action = async (fn: () => Promise<unknown>) => {
    setBusy(true); setError("");
    try { await fn(); await refresh(); await onChanged(); } catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  };
  return <div className="space-y-5">
    {error && <p role="alert" className="break-words text-sm text-red-600">{error}</p>}
    {editable && <form className="space-y-3 border-y border-[var(--line)] py-4" onSubmit={e => { e.preventDefault(); void action(async () => setPreview(await request<Preview>(`${base}/retention-preview?${new URLSearchParams({ kind, object_key: objectKey })}`))); }}>
      <div className="grid gap-3 sm:grid-cols-2"><label className="space-y-1 text-sm">对象类型<select aria-label="回收对象类型" className={input} value={kind} onChange={e => { setKind(e.target.value); setObjectKey(""); setPreview(null); }}>{[["asset", "测试资产"], ["case", "旧用例"], ["document", "旧资料"], ["run", "运行记录"], ["artifact", "证据附件"]].map(([value, text]) => <option key={value} value={value}>{text}</option>)}</select></label>
        <label className="space-y-1 text-sm">对象{kind === "asset" ? <select aria-label="回收对象" className={input} value={objectKey} required onChange={e => { setObjectKey(e.target.value); setPreview(null); }}><option value="">选择资产</option>{assets.map(a => <option key={a.asset_id} value={a.asset_id}>{a.title} · v{a.number}</option>)}</select> : <input aria-label="回收对象" className={input} value={objectKey} required onChange={e => { setObjectKey(e.target.value); setPreview(null); }} />}</label></div>
      <button className={button} disabled={busy || !objectKey}><Eye size={15} />检查引用</button>
    </form>}
    {preview && <section className="space-y-3 border-b border-[var(--line)] pb-4"><h2 className="break-words text-base font-semibold">{preview.title}</h2><p className="text-sm text-ink-500">{preview.references.length} 项引用 · 永久清理未开放</p><ul className="text-sm">{preview.protections.map(p => <li key={p}>{protections[p] ?? p}</li>)}</ul><label className="block space-y-1 text-sm">移入原因<textarea aria-label="移入原因" className={input} rows={2} value={reason} onChange={e => setReason(e.target.value)} /></label><button className={button} disabled={busy || !reason.trim() || !preview.soft_delete_allowed} onClick={() => void action(async () => { await post(`${base}/recycle-bin`, { kind: preview.kind, object_key: preview.object_key, reason, expected_revision: preview.retention_revision }); setPreview(null); setObjectKey(""); setReason(""); })}><Trash2 size={15} />移入回收站</button></section>}
    <div className="flex items-center justify-between"><h2 className="text-base font-semibold">回收站</h2><button title="刷新回收站" aria-label="刷新回收站" className={button} disabled={busy} onClick={() => void action(refresh)}><RefreshCw size={15} /></button></div>
    <div className="divide-y divide-[var(--line)] border-y border-[var(--line)]">{!items.length && <p className="py-6 text-sm text-ink-500">回收站为空</p>}{items.map(item => <article key={item.id} className="space-y-2 py-4"><div className="flex flex-wrap items-center justify-between gap-2"><h3 className="min-w-0 break-words text-sm font-semibold">{item.title}</h3>{editable && <button className={button} disabled={busy} onClick={() => void action(() => post(`${base}/recycle-bin/${item.id}/restore`, { expected_revision: item.revision }))}><ArchiveRestore size={15} />恢复</button>}</div><p className="break-words text-sm text-ink-500">{item.reason}</p><p className="text-xs text-ink-500">{item.references.length} 项引用 · {item.cleanup_due ? "保留期已到，待清理审查" : `至少保留至 ${new Date(item.retain_until).toLocaleDateString()}`} · 永久清理未开放</p>{item.protections.map(p => <p key={p} className="text-xs text-ink-500">{protections[p] ?? p}</p>)}</article>)}</div>
  </div>;
}

export function ContextPreview({ base, stageId }: { base: string; stageId: string }) {
  const [data, setData] = useState<{ sha256: string; payload: { model: { model: string }; formal_inputs: { version_id: string; kind: string; text: string }[]; source_manifest: { version_id: string; preview: string; total_chars: number }[] } } | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  return <div className="space-y-2"><button className={button} disabled={busy} onClick={async () => { setBusy(true); setError(""); try { setData(await post(`${base}/stages/${stageId}/context-preview`, {})); } catch (e) { setError((e as Error).message); } finally { setBusy(false); } }}><Eye size={15} />预览任务上下文</button>{error && <p role="alert" className="text-sm text-red-600">{error}</p>}{data && <details className="space-y-2 text-sm"><summary>模型 {data.payload.model.model} · {data.payload.formal_inputs.length} 项正式输入 · {data.payload.source_manifest.length} 项来源</summary>{data.payload.formal_inputs.map(item => <p key={item.version_id} className="whitespace-pre-wrap break-words border-l-2 border-[var(--line)] pl-3">{item.text}</p>)}{data.payload.source_manifest.map(item => <div key={item.version_id}><p className="text-xs text-ink-500">原文 {item.total_chars} 字符</p><p className="whitespace-pre-wrap break-words">{item.preview}</p></div>)}</details>}</div>;
}

type QueueData = { enabled: boolean; fixture_enabled: boolean; revision: number; configuration: { global_limit: number; project_limit: number; browser_limit: number; backlog_limit: number; model_limit: number; model_rpm: number; model_token_limit: number; batch_limit: number; collaboration_limit: number; paused: boolean }; items: { id: string; stage_id: string | null; service_id?: string | null; handler: string; generation: number; state: string; queue: string; error: string | null }[] };
const queueStates: Record<string, string> = { pending: "待投递", publishing: "投递中", published: "已投递", running: "处理中", cancelling: "取消中", unknown: "结果待核验", completed: "已完成", cancelled: "已取消", superseded: "派发已失效", blocked: "条件不满足", failed: "已失败" };
const queueErrors: Record<string, string> = { CAPACITY_WAIT: "等待配额", REDIS_PUBLISH_UNAVAILABLE: "Redis 连接受阻", WORKER_LOST_DO_NOT_REPLAY: "Worker 失联，禁止自动重放" };

export function QueuePanel({ base, flows, editable, onChanged }: { base: string; flows: Workflow[]; editable: boolean; onChanged: () => Promise<void> }) {
  const { user } = useAuth();
  const [data, setData] = useState<QueueData | null>(null);
  const [config, setConfig] = useState<QueueData["configuration"] | null>(null);
  const configRevision = useRef<number | null>(null);
  const [stageId, setStageId] = useState("");
  const [queue, setQueue] = useState("generation");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const refresh = async () => { const value = await request<QueueData>(`${base}/queue`); setData(value); setConfig(previous => previous ?? value.configuration); configRevision.current ??= value.revision; };
  useEffect(() => {
    let active = true;
    let pending = false;
    let previous = "";
    const tick = async () => {
      if (pending) return;
      pending = true;
      try {
        const value = await request<QueueData>(`${base}/queue`);
        const signature = JSON.stringify(value.items.map(item => [item.id, item.state]));
        if (active && previous && previous !== signature) await onChanged();
        previous = signature;
        if (active) { setData(value); setConfig(previous => previous ?? value.configuration); configRevision.current ??= value.revision; }
      } catch (e) { if (active) setError((e as Error).message); }
      finally { pending = false; }
    };
    void tick();
    const timer = setInterval(() => void tick(), 2500);
    return () => { active = false; clearInterval(timer); };
  }, [base]);
  const action = async (fn: () => Promise<unknown>) => { setBusy(true); setError(""); try { await fn(); await refresh(); await onChanged(); } catch (e) { setError((e as Error).message); } finally { setBusy(false); } };
  return <div className="space-y-5">{error && <p role="alert" className="break-words text-sm text-red-600">{error}</p>}<p className="text-sm text-ink-500">{data?.enabled ? "Redis 队列已启用" : "Redis 队列未启用"}</p>
    {data && config && user?.is_admin && editable && <form className="space-y-3 border-y border-[var(--line)] py-4" onSubmit={e => { e.preventDefault(); void action(async () => { const value = await post<{ configuration: QueueData["configuration"]; revision: number }>(`${base}/queue/configuration`, { ...config, expected_revision: configRevision.current }); setConfig(value.configuration); configRevision.current = value.revision; }); }}><div className="grid grid-cols-2 gap-3 sm:grid-cols-4">{([["global_limit", "总并行上限", 1], ["project_limit", "项目并行上限", 1], ["browser_limit", "浏览器类上限", 0], ["backlog_limit", "积压上限", 1]] as const).map(([key, label, minimum]) => <label key={key} className="space-y-1 text-sm">{label}<input aria-label={label} className={input} type="number" required min={minimum} max={key === "backlog_limit" ? 100000 : 10000} value={config[key]} onChange={e => setConfig({ ...config, [key]: Number(e.target.value) })} /></label>)}</div><label className="flex gap-2 text-sm"><input type="checkbox" checked={config.paused} onChange={e => setConfig({ ...config, paused: e.target.checked })} />暂停新投递与领取</label><button className={button} disabled={busy || !data.revision}><Save size={15} />保存容量</button></form>}
    {data?.fixture_enabled && editable && <form className="space-y-3 border-b border-[var(--line)] pb-4" onSubmit={e => { e.preventDefault(); void action(() => post(`${base}/stages/${stageId}/dispatch-fixture`, { queue, wait_ms: 1000 })); }}><div className="grid gap-3 sm:grid-cols-2"><label className="space-y-1 text-sm">协议验收阶段<select aria-label="协议验收阶段" className={input} required value={stageId} onChange={e => setStageId(e.target.value)}><option value="">选择待调度阶段</option>{flows.flatMap(f => f.stages.filter(s => s.state === "queued").map(s => <option key={s.id} value={s.id}>{f.name} · {s.role === "requirements" ? "需求分析" : "测试设计"}</option>))}</select></label><label className="space-y-1 text-sm">队列<select className={input} aria-label="验收队列" value={queue} onChange={e => setQueue(e.target.value)}><option value="generation">生成队列</option><option value="browser">浏览器类配额夹具</option></select></label></div><button className={button} disabled={busy || !stageId}><Play size={15} />投递协议夹具</button></form>}
    <div className="divide-y divide-[var(--line)] border-y border-[var(--line)]">{data?.items.map(item => <article key={item.id} className="space-y-2 py-3"><div className="flex flex-wrap items-center justify-between gap-2"><span className="text-sm">{queueStates[item.state] ?? item.state} · 派发 {item.generation} · {item.handler === "source.parse.v1" ? "资料解析" : item.queue === "browser" ? "浏览器类" : "生成"}</span>{editable && item.stage_id && ["pending", "publishing", "published", "running"].includes(item.state) && <button className={button} disabled={busy} onClick={() => void action(() => post(`${base}/stages/${item.stage_id}/cancel`, {}))}><Square size={14} />取消</button>}</div>{item.error && <p className="text-sm text-ink-500">{queueErrors[item.error] ?? "派发条件待核对"}</p>}</article>)}{data && !data.items.length && <p className="py-6 text-sm text-ink-500">暂无派发记录</p>}</div>
  </div>;
}
