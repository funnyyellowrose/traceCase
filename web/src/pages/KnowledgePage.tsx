import { useEffect, useRef, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { FileText, Upload, RefreshCw, Trash2, Search, ExternalLink } from "lucide-react";

type Doc = { id: string; filename: string; version: number; status: string; error_code: string | null };
type Source = { source_id: string; filename: string; version: number; page: number | null; line_start: number | null; line_end: number | null; text: string };
type Result = { status: string; latency_ms: number; claims: { text: string; source_id: string; quote: string }[]; sources: Source[] };

async function request<T>(url: string, init?: RequestInit): Promise<T> {
  const response = await fetch(url, { credentials: "same-origin", ...init });
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : `HTTP ${response.status}`);
  return data;
}

export function KnowledgePage() {
  const { pid } = useParams();
  const base = `/api/projects/${pid}/knowledge`;
  const [docs, setDocs] = useState<Doc[]>([]);
  const [editable, setEditable] = useState(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [question, setQuestion] = useState("");
  const [mode, setMode] = useState("hybrid");
  const [generate, setGenerate] = useState(true);
  const [result, setResult] = useState<Result | null>(null);
  const [opened, setOpened] = useState<Source | null>(null);
  const [replacement, setReplacement] = useState<Doc | null>(null);
  const file = useRef<HTMLInputElement>(null);
  const button = "inline-flex items-center justify-center gap-2 rounded border border-[var(--line)] px-3 py-2 text-sm disabled:opacity-50 hover:bg-[var(--panel2)]";
  const refresh = async () => {
    const data = await request<{ documents: Doc[]; can_edit: boolean }>(`${base}/documents`);
    setDocs(data.documents); setEditable(data.can_edit);
  };
  useEffect(() => {
    setResult(null); setOpened(null);
    refresh().catch(e => setError(e.message));
    const timer = setInterval(() => refresh().catch(() => {}), 2000);
    return () => clearInterval(timer);
  }, [base]);
  const mutate = async (action: () => Promise<unknown>) => {
    setBusy(true); setError(""); setResult(null); setOpened(null);
    try { await action(); await refresh(); } catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  };
  return <div className="min-w-0 space-y-6 text-ink-900">
    <div className="flex flex-wrap items-center justify-between gap-3">
      <h1 className="text-2xl font-semibold">项目知识库</h1>
      <Link className={button} to={`/projects/${pid}/requirement-drafts`}>需求测试草稿</Link>
      {editable && <button className={button} disabled={busy} onClick={() => { setReplacement(null); file.current?.click(); }}><Upload size={16} />上传文档</button>}
      <input ref={file} type="file" accept=".md,.txt,.pdf" className="hidden" onChange={e => {
        const selected = e.target.files?.[0]; e.target.value = "";
        if (!selected) return;
        if (selected.size > 2097152) { setError("文档不能超过 2 MiB"); return; }
        void mutate(() => request(`${base}/documents${replacement ? `/${replacement.id}` : ""}?filename=${encodeURIComponent(selected.name)}${replacement ? `&expected_version=${replacement.version}` : ""}`, { method: replacement ? "PUT" : "POST", body: selected }));
      }} />
    </div>
    {error && <div role="alert" className="break-words border-l-2 border-red-500 p-3 text-sm text-red-600">{error}</div>}
    <section className="border-y border-[var(--line)]">
      {docs.length === 0 && <p className="py-6 text-sm text-ink-500">暂无文档</p>}
      {docs.map(doc => <div key={doc.id} className="flex min-w-0 flex-wrap items-center gap-3 border-b border-[var(--line)] py-3 last:border-0">
        <FileText size={18} className="shrink-0 text-ink-500" />
        <div className="min-w-0 flex-1 basis-32"><p className="break-all text-sm font-medium">{doc.filename}</p><p className="break-all text-xs text-ink-500">v{doc.version} · {({ queued: "待索引", indexing: "索引中", ready: "可检索", failed: "索引失败" } as Record<string, string>)[doc.status]}{doc.error_code && ` · ${doc.error_code}`}</p></div>
        {editable && <div className="flex shrink-0 gap-1">
          <button title="更新文档" aria-label="更新文档" className={button} disabled={busy} onClick={() => { setReplacement(doc); file.current?.click(); }}><Upload size={16} /></button>
          <button title="重新索引" aria-label="重新索引" className={button} disabled={busy || !["ready", "failed"].includes(doc.status)} onClick={() => void mutate(() => request(`${base}/documents/${doc.id}/retry?expected_version=${doc.version}`, { method: "POST" }))}><RefreshCw size={16} /></button>
          <button title="删除文档" aria-label="删除文档" className={button} disabled={busy} onClick={() => { if (confirm(`删除 ${doc.filename}？`)) void mutate(() => request(`${base}/documents/${doc.id}`, { method: "DELETE" })); }}><Trash2 size={16} /></button>
        </div>}
      </div>)}
    </section>
    <form className="space-y-3" onSubmit={async e => {
      e.preventDefault(); setBusy(true); setError(""); setResult(null); setOpened(null);
      try { setResult(await request<Result>(`${base}/query`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ question, mode, generate }) })); }
      catch (e) { setError((e as Error).message); } finally { setBusy(false); }
    }}>
      <label htmlFor="knowledge-question" className="block text-sm font-medium">文档问题</label>
      <textarea id="knowledge-question" required minLength={2} maxLength={2000} rows={3} value={question} onChange={e => setQuestion(e.target.value)} className="w-full resize-y rounded border border-[var(--line)] bg-[var(--panel)] p-3 text-sm" />
      <div className="flex flex-wrap items-center gap-3">
        <div className="flex" role="group" aria-label="检索模式">{[["keyword", "关键词"], ["vector", "向量"], ["hybrid", "混合"]].map(([value, label]) => <button type="button" key={value} aria-pressed={mode === value} className={`${button} ${mode === value ? "bg-brand-50 text-brand-700" : ""}`} onClick={() => setMode(value)}>{label}</button>)}</div>
        <label className="flex items-center gap-2 text-sm"><input type="checkbox" checked={generate} onChange={e => setGenerate(e.target.checked)} />生成回答</label>
        <button className={`${button} sm:ml-auto`} disabled={busy || question.trim().length < 2}><Search size={16} />{busy ? "处理中…" : "查询"}</button>
      </div>
    </form>
    {result && <section className="space-y-4 border-t border-[var(--line)] pt-5">
      <p className="text-sm text-ink-500">{result.status === "insufficient_evidence" ? "文档证据不足，无法回答。" : result.status === "answered" ? "回答" : "检索结果"} · {result.latency_ms} ms</p>
      {result.claims.map((claim, i) => <div key={i} className="space-y-2"><p className="whitespace-pre-wrap break-words text-sm">{claim.text}</p><blockquote className="whitespace-pre-wrap break-words border-l-2 border-brand-500 pl-3 text-sm text-ink-500">{claim.quote}</blockquote></div>)}
      {result.sources.map((source, i) => <article key={source.source_id} className="rounded border border-[var(--line)] p-4">
        <button className="flex max-w-full items-center gap-2 text-left text-sm font-medium" onClick={async () => {
          try { setOpened(await request<Source>(`${base}/sources/${source.source_id}`)); } catch (e) { setOpened(null); setError((e as Error).message); }
        }}><ExternalLink size={14} className="shrink-0" /><span className="break-all">[{i + 1}] {source.filename} · v{source.version} · {source.page ? `第 ${source.page} 页` : `行 ${source.line_start}–${source.line_end}`}</span></button>
        <p className="mt-2 whitespace-pre-wrap break-words text-sm text-ink-600">{source.text}</p>
      </article>)}
    </section>}
    {opened && <section className="border-t border-[var(--line)] pt-4"><h2 className="break-all text-sm font-semibold">{opened.filename} · v{opened.version}</h2><pre className="mt-2 whitespace-pre-wrap break-words font-sans text-sm">{opened.text}</pre></section>}
  </div>;
}
