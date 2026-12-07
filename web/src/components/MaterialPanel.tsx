import { useEffect, useRef, useState } from "react";
import { Check, ChevronLeft, ChevronRight, Download, Eye, FileText, RefreshCw, RotateCcw, Save, Square, Trash2, Upload } from "lucide-react";
import { deliveryPost as post, deliveryRequest as request, type AssetVersion } from "../lib/delivery";

const control = "w-full min-w-0 rounded border border-[var(--line)] bg-[var(--panel)] px-3 py-2 text-sm";
const button = "inline-flex min-h-9 items-center justify-center gap-2 rounded border border-[var(--line)] px-3 py-2 text-sm disabled:opacity-40";
type Job = { id: string; state: string; revision: number; reason: string | null; attempt: number };
type Parse = { id: string; sha256: string; complete: boolean; chunks: number; warnings: number; parser_version: string };
type Material = { id: string; filename: string; bytes: number; source_sha256: string; jobs: Job[]; parses: Parse[]; target_asset_id: string | null; target_revision: number; publications: { parse_id: string; version_id: string; number: number }[] };
type Chunk = { ordinal: number; kind: string; text: string; headings: string[]; location: Record<string, unknown>; metadata: Record<string, unknown>; start: number; end: number };
type Preview = { id: string; filename: string; sha256: string; parser_version: string; source_sha256: string; complete: boolean; total_chars: number; total_chunks: number; chunks: Chunk[]; offset: number; next_offset: number | null; target_revision: number; warnings: { id: string; code: string; location: Record<string, unknown>; blocking: boolean }[] };
const states: Record<string, string> = { queued: "待解析", running: "解析中", completed: "解析完成", failed: "解析失败", blocked: "解析阻塞", cancelled: "已取消", needs_verification: "解析中断，待处理" };
const warningNames: Record<string, string> = {
  EMBEDDED_IMAGE_NOT_EXTRACTED: "图片内容未提取", HTML_RENDERING_NOT_INTERPRETED: "HTML 按原文保存，未解释渲染效果",
  DOCX_AUTOMATIC_NUMBERING_NOT_RENDERED: "Word 自动编号未展开", DOCX_NESTED_TABLE_REQUIRES_MANUAL_MATERIAL: "嵌套表格需要补充可提取材料",
  DOCX_AUXILIARY_LAYOUT_REQUIRES_REVIEW: "页眉、页脚或注释已提取，布局关系待核对", EMBEDDED_OBJECT_NOT_EXTRACTED: "嵌入对象未提取",
  DOCX_TRACKED_OR_COMPLEX_CONTENT: "修订或复杂 Word 内容需要补充材料", HIDDEN_SHEET_INCLUDED: "已包含隐藏工作表",
  FORMULA_NOT_EVALUATED: "公式未计算，保留公式及已有缓存", SPREADSHEET_COMPLEX_OBJECT_NOT_EXTRACTED: "图表、透视表或外部对象未提取",
  PDF_LAYOUT_REQUIRES_REVIEW: "PDF 布局及表格列关系待核对", PDF_SCANNED_PAGE: "扫描页面无法提取正文",
  PDF_EMPTY_PAGE: "页面没有可提取文字", PDF_FORM_VALUES_REQUIRE_REVIEW: "PDF 表单字段待核对",
};
const failureNames: Record<string, string> = {
  MATERIAL_PACKAGE_INVALID: "文件容器损坏或格式不匹配", MATERIAL_PARSE_FAILED: "无法解析文件",
  MATERIAL_EMPTY_OR_SCANNED: "文件为空或仅包含扫描图片", MATERIAL_PARSE_TIMEOUT: "解析超时",
  MATERIAL_PARSER_PROCESS_FAILED: "解析进程中断或超过资源限制", MATERIAL_TEXT_LIMIT: "正文超过解析上限",
  MATERIAL_CHUNK_LIMIT: "结构片段超过解析上限", MATERIAL_UTF8_REQUIRED: "Markdown 需要 UTF-8 编码",
  MATERIAL_FORMAT_MISMATCH: "文件内容与扩展名不符", MATERIAL_ENCRYPTED_UNSUPPORTED: "文件已加密",
  SOURCE_PARSER_CHANGED_RETRY_REQUIRED: "解析器已更新，需要明确重新解析", SERVICE_OWNER_LOST_EXPLICIT_RETRY_REQUIRED: "解析进程失联，等待明确重试",
  OBJECT_IN_RECYCLE_BIN: "原文件已移入回收站", SERVICE_DEADLINE_EXCEEDED: "解析任务已过期",
};

function locationOf(value: Record<string, unknown>) {
  return [value.sheet ? `工作表 ${value.sheet}` : "", value.range ? `${value.range}` : "",
    value.page ? `第 ${value.page} 页` : "", value.table ? `表 ${value.table}` : "",
    value.paragraph ? `段落 ${value.paragraph}` : "", value.line_start ? `行 ${value.line_start}${value.line_end && value.line_end !== value.line_start ? `–${value.line_end}` : ""}` : "",
    value.row ? `第 ${value.row} 行` : "", value.cell ? `${value.cell}` : "", value.part ? `${value.part}` : ""].filter(Boolean).join(" · ");
}

export function MaterialPanel({ base, assets, editable, onChanged }: { base: string; assets: AssetVersion[]; editable: boolean; onChanged: () => Promise<void> }) {
  const [items, setItems] = useState<Material[]>([]);
  const [maxBytes, setMaxBytes] = useState(0);
  const [queueEnabled, setQueueEnabled] = useState(false);
  const [file, setFile] = useState<File | null>(null);
  const [target, setTarget] = useState("");
  const [selectedId, setSelectedId] = useState("");
  const [parseId, setParseId] = useState("");
  const [preview, setPreview] = useState<Preview | null>(null);
  const [acknowledged, setAcknowledged] = useState<string[]>([]);
  const [reason, setReason] = useState("");
  const [retryReason, setRetryReason] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const fileInput = useRef<HTMLInputElement>(null);
  const selected = items.find(item => item.id === selectedId);
  const latest = selected?.jobs[0];
  const published = selected?.publications.find(p => p.parse_id === parseId);
  const refresh = async () => {
    const value = await request<{ items: Material[]; max_bytes: number; queue_enabled: boolean }>(`${base}/materials`);
    setItems(value.items); setMaxBytes(value.max_bytes); setQueueEnabled(value.queue_enabled);
    return value;
  };
  useEffect(() => {
    let active = true;
    let pending = false;
    const tick = async () => {
      if (pending) return;
      pending = true;
      try {
        const value = await request<{ items: Material[]; max_bytes: number; queue_enabled: boolean }>(`${base}/materials`);
        if (active) { setItems(value.items); setMaxBytes(value.max_bytes); setQueueEnabled(value.queue_enabled); }
      } catch (e) { if (active) setError((e as Error).message); }
      finally { pending = false; }
    };
    void tick();
    const timer = setInterval(() => void tick(), 2000);
    return () => { active = false; clearInterval(timer); };
  }, [base]);
  const act = async (fn: () => Promise<unknown>) => {
    setBusy(true); setError("");
    try { await fn(); await refresh(); await onChanged(); }
    catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  };
  const open = async (material: Material, id?: string) => {
    setSelectedId(material.id); setPreview(null); setAcknowledged([]); setReason(""); setRetryReason("");
    const next = id ?? material.parses[0]?.id ?? "";
    setParseId(next);
    if (next) setPreview(await request<Preview>(`${base}/material-parses/${next}`));
  };
  const upload = async () => {
    if (!file) return;
    if (file.size > maxBytes) throw new Error(`文件超过 ${Math.round(maxBytes / 1024 / 1024)} MB 上限。`);
    const bytes = await file.arrayBuffer();
    const hash = [...new Uint8Array(await crypto.subtle.digest("SHA-256", bytes))].map(v => v.toString(16).padStart(2, "0")).join("");
    const asset = assets.find(a => a.asset_id === target);
    const params = new URLSearchParams({ filename: file.name, expected_revision: String(asset?.number ?? 0) });
    if (asset) params.set("target_asset_id", asset.asset_id);
    const storage = `tp.delivery.material:${base}:${params}:${hash}`;
    const key = sessionStorage.getItem(storage) ?? crypto.randomUUID();
    sessionStorage.setItem(storage, key);
    const result = await request<Material>(`${base}/materials?${params}`, { method: "POST", body: file,
      headers: { "Content-Type": "application/octet-stream", "Idempotency-Key": key } });
    sessionStorage.removeItem(storage);
    setSelectedId(result.id); setPreview(null); setParseId(""); setFile(null);
    if (fileInput.current) fileInput.current.value = "";
  };
  return <div className="min-w-0 space-y-5">
    {error && <p role="alert" className="break-words text-sm text-red-600">{error}</p>}
    {editable && <form className="space-y-3 border-y border-[var(--line)] py-4" onSubmit={e => { e.preventDefault(); void act(upload); }}>
      <div className="grid gap-3 md:grid-cols-2"><label className="space-y-1 text-sm">资料文件<input ref={fileInput} aria-label="资料文件" type="file" required accept=".docx,.pdf,.md,.xlsx" className={`${control} file:mr-2 file:rounded file:border-0 file:bg-[var(--panel2)] file:px-2 file:py-1 file:text-sm`} onChange={e => setFile(e.target.files?.[0] ?? null)} /></label>
        <label className="space-y-1 text-sm">资料版本<select aria-label="上传资料版本" className={control} value={target} onChange={e => setTarget(e.target.value)}><option value="">新资料</option>{assets.filter(a => a.kind === "source").map(a => <option key={a.asset_id} value={a.asset_id}>{a.title} · 当前 v{a.number}</option>)}</select></label></div>
      <div className="flex flex-wrap items-center gap-3"><button className={button} disabled={busy || !file || !queueEnabled}><Upload size={15} />上传并解析</button><span className="text-xs text-ink-500">DOCX / PDF / Markdown / XLSX · {Math.round(maxBytes / 1024 / 1024)} MB{!queueEnabled && " · 队列未启用"}</span></div>
    </form>}
    <div className="flex items-center justify-between gap-2"><h2 className="text-base font-semibold">上传资料</h2><button title="刷新资料" aria-label="刷新资料" className={button} disabled={busy} onClick={() => void act(refresh)}><RefreshCw size={15} /></button></div>
    <div className="divide-y divide-[var(--line)] border-y border-[var(--line)]">{!items.length && <p className="py-5 text-sm text-ink-500">暂无上传资料</p>}{items.map(item => <article key={item.id} className="flex flex-wrap items-start justify-between gap-3 py-3"><div className="min-w-0 flex-1 basis-40"><h3 className="break-words text-sm font-semibold"><FileText size={15} className="mr-2 inline" />{item.filename}</h3><p className="mt-1 break-words text-xs text-ink-500">{states[item.jobs[0]?.state] ?? "等待解析"} · {Math.ceil(item.bytes / 1024)} KB · {item.publications.length ? `已保存 ${item.publications.length} 个版本` : "尚未保存为资料版本"}</p>{item.jobs[0]?.reason && <p className="mt-1 break-words text-xs text-red-600">{failureNames[item.jobs[0].reason] ?? "解析条件待核对"}</p>}</div><div className="flex shrink-0 items-center gap-2"><a className={button} href={`${base}/materials/${item.id}/original`} title="下载原文件" aria-label={`下载原文件 ${item.filename}`}><Download size={15} /></a><button className={button} disabled={busy} onClick={() => void act(() => open(item))}><Eye size={15} />查看</button></div></article>)}</div>
    {selected && <section className="min-w-0 space-y-4 border-b border-[var(--line)] pb-5">
      <div className="flex flex-wrap items-center justify-between gap-2"><h2 className="min-w-0 break-words text-base font-semibold">{selected.filename}</h2><div className="flex gap-2">{editable && latest && ["queued", "running"].includes(latest.state) && <button className={button} disabled={busy} onClick={() => void act(() => post(`${base}/material-jobs/${latest.id}/cancel`, { expected_revision: latest.revision }))}><Square size={15} />取消解析</button>}{editable && <button title="移入回收站" aria-label="回收上传资料" className={button} disabled={busy} onClick={() => void act(async () => { await post(`${base}/recycle-bin`, { kind: "upload", object_key: selected.id, reason: "人工回收上传资料" }); setSelectedId(""); setPreview(null); })}><Trash2 size={15} /></button>}</div></div>
      {latest && <p className="text-sm text-ink-500">{states[latest.state] ?? latest.state} · 尝试 {latest.attempt}</p>}
      {selected.parses.length > 0 && <label className="block space-y-1 text-sm">解析记录<select aria-label="解析记录" className={control} value={parseId} onChange={e => void act(() => open(selected, e.target.value))}><option value="">选择解析记录</option>{selected.parses.map((p, i) => <option key={p.id} value={p.id}>记录 {selected.parses.length - i} · {p.parser_version} · {p.chunks} 个片段 · {selected.publications.find(v => v.parse_id === p.id) ? "已保存" : "未保存"}</option>)}</select></label>}
      {!preview && selected.parses.length > 0 && <button className={button} disabled={busy} onClick={() => void act(() => open(selected))}><Eye size={15} />预览最新解析</button>}
      {preview && <>
        <div className="flex flex-wrap items-center justify-between gap-2"><h3 className="text-base font-semibold">解析预览</h3><span className="text-xs text-ink-500">{preview.total_chars} 字符 · {preview.total_chunks} 个片段 · {preview.complete ? "提取完成" : "材料不完整"}</span></div>
        <details className="text-xs text-ink-500"><summary>文件与解析标识</summary><p className="mt-2 break-all">文件 SHA256：{preview.source_sha256}</p><p className="mt-1 break-all">解析：{preview.parser_version} · {preview.sha256}</p></details>
        {!!preview.warnings.length && <fieldset className="space-y-2 border-l-2 border-amber-500 pl-3"><legend className="text-sm font-semibold">解析警告</legend>{preview.warnings.map(w => <label key={w.id} className="flex items-start gap-2 text-sm">{editable && !published && <input aria-label={`确认警告 ${w.code}`} type="checkbox" className="mt-1 shrink-0" disabled={w.blocking} checked={acknowledged.includes(w.id)} onChange={e => setAcknowledged(e.target.checked ? [...acknowledged, w.id] : acknowledged.filter(id => id !== w.id))} />}<span className="min-w-0 break-words">{warningNames[w.code] ?? "复杂内容待核对"}{locationOf(w.location) && ` · ${locationOf(w.location)}`}{w.blocking && " · 阻止保存"}</span></label>)}</fieldset>}
        <div className="divide-y divide-[var(--line)] border-y border-[var(--line)]">{preview.chunks.map(chunk => <article key={chunk.ordinal} className="min-w-0 space-y-2 py-3"><p className="break-words text-xs text-ink-500">片段 {chunk.ordinal + 1} · {locationOf(chunk.location)}{chunk.headings.length > 0 && ` · ${chunk.headings.join(" / ")}`}</p><p className="whitespace-pre-wrap break-words text-sm">{chunk.text}</p>{Object.keys(chunk.metadata).length > 0 && <details className="text-xs text-ink-500"><summary>结构信息</summary><pre className="mt-2 whitespace-pre-wrap break-words">{JSON.stringify(chunk.metadata, null, 2)}</pre></details>}</article>)}</div>
        <div className="flex items-center justify-between gap-2"><span className="text-xs text-ink-500">{preview.offset + 1}–{Math.min(preview.offset + preview.chunks.length, preview.total_chunks)} / {preview.total_chunks}</span><div className="flex gap-2"><button title="上一页片段" aria-label="上一页片段" className={button} disabled={busy || preview.offset === 0} onClick={() => void act(async () => setPreview(await request<Preview>(`${base}/material-parses/${parseId}?offset=${Math.max(0, preview.offset - 20)}`)))}><ChevronLeft size={16} /></button><button title="下一页片段" aria-label="下一页片段" className={button} disabled={busy || preview.next_offset === null} onClick={() => void act(async () => setPreview(await request<Preview>(`${base}/material-parses/${parseId}?offset=${preview.next_offset}`)))}><ChevronRight size={16} /></button></div></div>
        {published ? <p className="flex items-center gap-2 text-sm text-emerald-700"><Check size={15} />已保存为资料 v{published.number}</p> : editable && <form className="space-y-3 border-t border-[var(--line)] pt-4" onSubmit={e => { e.preventDefault(); void act(async () => { await post(`${base}/material-parses/${parseId}/publish`, { expected_revision: preview.target_revision, parse_sha256: preview.sha256, acknowledged_warnings: acknowledged, reason }); setReason(""); }); }}><label className="block space-y-1 text-sm">核对记录<textarea aria-label="资料核对记录" className={control} rows={2} required maxLength={1000} value={reason} onChange={e => setReason(e.target.value)} /></label><button className={button} disabled={busy || !preview.complete || !reason.trim() || acknowledged.length !== preview.warnings.length}><Save size={15} />保存资料版本</button></form>}
      </>}
      {editable && latest && ["completed", "failed", "cancelled", "blocked", "needs_verification"].includes(latest.state) && <form className="space-y-2 border-t border-[var(--line)] pt-4" onSubmit={e => { e.preventDefault(); void act(async () => { await post(`${base}/materials/${selected.id}/retry`, { expected_job_id: latest.id, expected_revision: latest.revision, reason: retryReason }, true); setRetryReason(""); }); }}><label className="block space-y-1 text-sm">{latest.state === "completed" ? "重解析原因" : "重试原因"}<input aria-label="解析重试原因" required maxLength={1000} className={control} value={retryReason} onChange={e => setRetryReason(e.target.value)} /></label><button className={button} disabled={busy || !retryReason.trim() || !queueEnabled}><RotateCcw size={15} />{latest.state === "completed" ? "创建重解析记录" : "明确重试解析"}</button></form>}
    </section>}
  </div>;
}
