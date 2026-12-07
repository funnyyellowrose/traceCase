import { useEffect, useState } from "react";
import { BookOpen, ChevronLeft, ChevronRight, Layers, RefreshCw, RotateCcw, Search, Square, X } from "lucide-react";
import { deliveryPost as post, deliveryRequest as request, type AssetVersion } from "../lib/delivery";

const control = "w-full min-w-0 rounded border border-[var(--line)] bg-[var(--panel)] px-3 py-2 text-sm";
const button = "inline-flex min-h-9 items-center justify-center gap-2 rounded border border-[var(--line)] px-3 py-2 text-sm disabled:opacity-40";
const states: Record<string, string> = { queued: "待构建", running: "构建中", completed: "构建完成", cancelled: "已取消", failed: "构建失败", blocked: "构建阻塞", needs_verification: "构建中断，待处理" };
const authorities: Record<string, string> = { raw_source: "原始资料", reviewed_source: "已审核资料", confirmed_rule: "已确认规则", reviewed_case: "已审核用例", reviewed_baseline: "已审核基线", draft_rule: "规则草稿", draft_case: "用例草稿", draft_baseline: "基线草稿" };
type Job = { id: string; state: string; revision: number; reason: string | null; result: { completed_chunks: number; total_chunks: number } };
type IndexStatus = { version_id: string; head_revision: number; active_index_id: string | null; jobs: Job[]; indexes: { id: string; state: string; total_chunks: number; manifest_sha256: string | null }[] };
type Chunk = { ordinal: number; start: number; end: number; text: string; location: Record<string, unknown>; headings: string[]; metadata: Record<string, unknown>; sha256: string };
type ReadResult = { version_id: string; title: string; number: number; authority: string; historical: boolean; chunks: Chunk[]; offset: number; total_chunks: number; next_offset: number | null; parse_warnings: unknown[] };
type Citation = { version_id: string; title: string; number: number; ordinal: number; offset: number; text: string; authority: string; historical: boolean; location: Record<string, unknown>; metadata: Record<string, unknown>; sha256: string; index_id: string | null; lexical_score: number; vector_score: number | null; score: number; parse_warnings: unknown[] };
type SearchResult = { retrieval_id: string; items: Citation[]; mode: string; status: string };

function locationOf(value: Record<string, unknown>) {
  return [value.sheet ? `工作表 ${value.sheet}` : "", value.range ? String(value.range) : "", value.page ? `第 ${value.page} 页` : "", value.table ? `表 ${value.table}` : "", value.row ? `第 ${value.row} 行` : "", value.paragraph ? `段落 ${value.paragraph}` : "", value.line_start ? `行 ${value.line_start}` : "", value.part ? String(value.part) : ""].filter(Boolean).join(" · ");
}

export function RetrievalPanel({ base, assets, editable }: { base: string; assets: AssetVersion[]; editable: boolean }) {
  const [assetId, setAssetId] = useState("");
  const [versions, setVersions] = useState<AssetVersion[]>([]);
  const [versionId, setVersionId] = useState("");
  const [selection, setSelection] = useState<string[]>([]);
  const [historical, setHistorical] = useState(false);
  const [status, setStatus] = useState<IndexStatus | null>(null);
  const [reason, setReason] = useState("");
  const [query, setQuery] = useState("");
  const [mode, setMode] = useState("hybrid");
  const [approved, setApproved] = useState(false);
  const [result, setResult] = useState<SearchResult | null>(null);
  const [reading, setReading] = useState<ReadResult | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const selectedVersion = versions.find(v => v.version_id === versionId);
  const latest = status?.jobs[0];
  const refresh = async () => { if (versionId) setStatus(await request<IndexStatus>(`${base}/retrieval/versions/${versionId}`)); };
  useEffect(() => { if (!assetId && assets.length) setAssetId(assets[0].asset_id); }, [assets, assetId]);
  useEffect(() => {
    let active = true;
    setVersions([]); setVersionId(""); setStatus(null); setReading(null); setResult(null); setSelection([]);
    if (assetId) void request<{ items: AssetVersion[] }>(`${base}/assets/${assetId}/versions`).then(v => {
      if (active) { setVersions(v.items); setVersionId(v.items[0]?.version_id ?? ""); setSelection(v.items[0] ? [v.items[0].version_id] : []); }
    }).catch(e => { if (active) setError((e as Error).message); });
    return () => { active = false; };
  }, [base, assetId]);
  useEffect(() => {
    let active = true, pending = false;
    const tick = async () => {
      if (!versionId || pending) return;
      pending = true;
      try { const v = await request<IndexStatus>(`${base}/retrieval/versions/${versionId}`); if (active) setStatus(v); }
      catch (e) { if (active) setError((e as Error).message); }
      finally { pending = false; }
    };
    void tick(); const timer = setInterval(() => void tick(), 2000);
    return () => { active = false; clearInterval(timer); };
  }, [base, versionId]);
  const act = async (fn: () => Promise<unknown>) => { setBusy(true); setError(""); try { await fn(); await refresh(); } catch (e) { setError((e as Error).message); } finally { setBusy(false); } };
  const read = async (vid: string, offset = 0) => setReading(await request<ReadResult>(`${base}/retrieval/versions/${vid}/chunks?offset=${offset}&allow_historical=${historical}`));
  const choices = [...assets.filter(a => a.version_id !== versionId), ...(selectedVersion ? [selectedVersion] : [])];
  return <div className="min-w-0 space-y-5">
    {error && <p role="alert" className="break-words text-sm text-red-600">{error}</p>}
    {!assets.length ? <p className="py-5 text-sm text-ink-500">暂无资料版本</p> : <>
      <div className="grid min-w-0 gap-3 sm:grid-cols-2"><label className="space-y-1 text-sm">资料与测试资产<select aria-label="检索资产" className={control} value={assetId} onChange={e => setAssetId(e.target.value)}>{assets.map(a => <option key={a.asset_id} value={a.asset_id}>{a.title}</option>)}</select></label><label className="space-y-1 text-sm">版本<select aria-label="检索版本" className={control} value={versionId} onChange={e => { setVersionId(e.target.value); setSelection([e.target.value]); setResult(null); setReading(null); setStatus(null); }}><option value="" disabled>选择版本</option>{versions.map(v => <option key={v.version_id} value={v.version_id}>v{v.number}{v.is_current ? " · 最新" : " · 历史"}</option>)}</select></label></div>
      <label className="flex items-start gap-2 text-sm"><input aria-label="允许读取明确选择的历史版本" type="checkbox" checked={historical} onChange={e => { setHistorical(e.target.checked); setResult(null); setReading(null); }} /><span>允许读取明确选择的历史版本</span></label>
      {status && <section className="space-y-3 border-y border-[var(--line)] py-4"><div className="flex flex-wrap items-center justify-between gap-2"><h2 className="text-base font-semibold">版本索引</h2><button title="刷新索引" aria-label="刷新索引" className={button} disabled={busy} onClick={() => void act(refresh)}><RefreshCw size={16} /></button></div><p className="break-words text-sm text-ink-500">{status.active_index_id ? `可用索引 · 修订 ${status.head_revision}` : "尚无可用索引"}{latest && ` · ${states[latest.state] ?? latest.state} · ${latest.result.completed_chunks} / ${latest.result.total_chunks}`}</p>{latest?.reason && <p className="break-words text-sm text-amber-700">{latest.reason === "SERVICE_OWNER_LOST_EXPLICIT_RETRY_REQUIRED" ? "索引任务中断，需要明确处理。" : "构建未完成，可核对状态后续建或重新构建。"}</p>}
        {editable && <><label className="block space-y-1 text-sm">索引操作原因<input aria-label="索引操作原因" className={control} maxLength={1000} value={reason} onChange={e => setReason(e.target.value)} /></label><div className="flex flex-wrap gap-2"><button className={button} disabled={busy || !reason.trim() || !selectedVersion?.is_current || !!latest && ["queued", "running", "needs_verification"].includes(latest.state)} onClick={() => void act(() => post(`${base}/retrieval/versions/${versionId}/build`, { reason, expected_head_revision: status.head_revision }, true))}><Layers size={15} />{status.active_index_id ? "重新构建索引" : "构建索引"}</button>{latest && ["failed", "blocked", "cancelled", "needs_verification"].includes(latest.state) && <button className={button} disabled={busy || !reason.trim()} onClick={() => void act(() => post(`${base}/retrieval/jobs/${latest.id}/retry`, { expected_job_id: latest.id, expected_revision: latest.revision, reason }, true))}><RotateCcw size={15} />明确续建索引</button>}{latest && ["queued", "running"].includes(latest.state) && <button className={button} disabled={busy || !reason.trim()} onClick={() => void act(() => post(`${base}/retrieval/jobs/${latest.id}/cancel`, { expected_revision: latest.revision, reason }))}><Square size={15} />取消构建</button>}{latest?.state === "needs_verification" && <button className={button} disabled={busy || !reason.trim()} onClick={() => void act(() => post(`${base}/retrieval/jobs/${latest.id}/abandon`, { expected_revision: latest.revision, reason }))}><X size={15} />结束此次构建</button>}</div></>}
        {status.active_index_id && <details className="text-xs text-ink-500"><summary>索引标识</summary><p className="mt-2 break-all">{status.active_index_id}</p><p className="mt-1 break-all">{status.indexes.find(i => i.id === status.active_index_id)?.manifest_sha256}</p></details>}
      </section>}
      <form className="space-y-3" onSubmit={e => { e.preventDefault(); void act(async () => { setResult(null); setResult(await post<SearchResult>(`${base}/retrieval/search`, { query, mode, authority: approved ? "approved" : "all", version_ids: selection, allow_historical: historical })); }); }}>
        <fieldset className="space-y-2"><legend className="mb-2 text-sm font-semibold">检索范围</legend><div className="max-h-44 space-y-2 overflow-y-auto">{choices.map(v => <label key={v.version_id} className="flex items-start gap-2 text-sm"><input type="checkbox" aria-label={`检索范围 ${v.title} v${v.number}`} checked={selection.includes(v.version_id)} onChange={e => { setSelection(e.target.checked ? [...selection, v.version_id] : selection.filter(id => id !== v.version_id)); setResult(null); }} /><span className="min-w-0 break-words">{v.title} · v{v.number}{!v.is_current && " · 历史"}</span></label>)}</div></fieldset>
        <div className="flex flex-wrap items-center gap-3"><div className="flex flex-wrap border-b border-[var(--line)]" role="group" aria-label="检索模式">{[["hybrid", "混合"], ["keyword", "关键词"], ["vector", "向量"]].map(([value, label]) => <button type="button" key={value} className={`min-h-9 border-b-2 px-3 text-sm ${mode === value ? "border-brand-600 text-brand-700" : "border-transparent text-ink-500"}`} aria-pressed={mode === value} onClick={() => { setMode(value); setResult(null); }}>{label}</button>)}</div><label className="flex items-center gap-2 text-sm"><input type="checkbox" aria-label="仅已审核依据" checked={approved} onChange={e => { setApproved(e.target.checked); setResult(null); }} />仅已审核依据</label></div>
        <label className="block space-y-1 text-sm">检索内容<input aria-label="检索内容" className={control} required maxLength={1000} value={query} onChange={e => setQuery(e.target.value)} /></label><div className="flex flex-wrap gap-2"><button className={button} disabled={busy || !selection.length || !query.trim()}><Search size={15} />检索</button><button type="button" className={button} disabled={busy || !versionId} onClick={() => void act(() => read(versionId))}><BookOpen size={15} />从头阅读全部片段</button></div>
      </form>
      {result && <section className="space-y-3 border-t border-[var(--line)] pt-4"><h2 className="text-base font-semibold">检索结果</h2><p className="text-xs text-ink-500">{result.items.length} 个候选片段 · {result.mode === "hybrid" ? "混合" : result.mode === "vector" ? "向量" : "关键词"} · 引用记录 {result.retrieval_id.slice(0, 8)}</p>{!result.items.length && <p className="text-sm text-ink-500">{result.status === "no_matching_sources" ? "当前范围没有符合审核条件的资料" : "没有匹配片段"}</p>}<div className="divide-y divide-[var(--line)] border-y border-[var(--line)]">{result.items.map(item => <article key={`${item.version_id}:${item.ordinal}`} className="min-w-0 space-y-2 py-4"><div className="flex flex-wrap items-start justify-between gap-2"><h3 className="min-w-0 break-words text-sm font-semibold">{item.title} · v{item.number}{item.historical && " · 历史"}</h3><span className="text-xs text-ink-500">{authorities[item.authority]}</span></div><p className="break-words text-xs text-ink-500">片段 {item.ordinal + 1} · {locationOf(item.location)}</p><p className="whitespace-pre-wrap break-words text-sm">{item.text}</p><button type="button" className={button} disabled={busy} onClick={() => void act(() => read(item.version_id, Math.floor(item.ordinal / 20) * 20))}><BookOpen size={15} />打开来源片段</button><details className="text-xs text-ink-500"><summary>引用与结构信息</summary><p className="mt-2 break-all">SHA256：{item.sha256}</p><p className="mt-1 break-all">索引：{item.index_id ?? "原文关键词检索"}</p><pre className="mt-2 whitespace-pre-wrap break-words">{JSON.stringify(item.metadata, null, 2)}</pre></details></article>)}</div></section>}
      {reading && <section className="min-w-0 space-y-3 border-t border-[var(--line)] pt-4">
        <h2 className="break-words text-base font-semibold">来源阅读 · {reading.title} · v{reading.number}{reading.historical && " · 历史"}</h2>
        {reading.parse_warnings.length > 0 && <p className="text-sm text-amber-700">来源含 {reading.parse_warnings.length} 项解析警告，布局或复杂内容需要核对</p>}
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="text-xs text-ink-500">片段 {reading.offset + 1}–{reading.offset + reading.chunks.length} / {reading.total_chunks} · {authorities[reading.authority]}</span>
          <div className="flex gap-2">
            <button title="上一页来源" aria-label="上一页来源" className={button} disabled={busy || reading.offset === 0} onClick={() => void act(() => read(reading.version_id, Math.max(0, reading.offset - 20)))}><ChevronLeft size={16} /></button>
            <button title="下一页来源" aria-label="下一页来源" className={button} disabled={busy || reading.next_offset === null} onClick={() => void act(() => read(reading.version_id, reading.next_offset!))}><ChevronRight size={16} /></button>
          </div>
        </div>
        <div className="divide-y divide-[var(--line)] border-y border-[var(--line)]">{reading.chunks.map(chunk => <article key={chunk.ordinal} className="min-w-0 space-y-2 py-3"><p className="break-words text-xs text-ink-500">片段 {chunk.ordinal + 1} · {locationOf(chunk.location)}</p><p className="whitespace-pre-wrap break-words text-sm">{chunk.text}</p>{Object.keys(chunk.metadata).length > 0 && <details className="text-xs text-ink-500"><summary>来源结构信息</summary><pre className="mt-2 whitespace-pre-wrap break-words">{JSON.stringify(chunk.metadata, null, 2)}</pre></details>}</article>)}</div>
      </section>}
    </>}
  </div>;
}
