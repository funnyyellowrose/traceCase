import { useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { Check, FilePlus2, Plus, Save, Trash2, X } from "lucide-react";
import { Button } from "../components/ui";

type Citation = { source_id: string; quote: string };
type Statement = { id: string; text: string; basis: "source_requirement" | "model_suggestion"; citations: Citation[] };
type Content = { name: string; objective: Statement; preconditions: Statement[]; steps: Statement[]; expected: Statement[]; negative_boundaries: Statement[]; questions: string[] };
type Source = { source_id: string; document_id: string; filename: string; version: number; text: string; line_start?: number; line_end?: number; page?: number };
type Draft = { id: string; revision: number; status: string; scope: string; documents: { id: string; version: number; filename: string }[]; content: Content | Record<string, never>; sources: Source[]; sources_changed: boolean; case_id: number | null; review?: { decisions: Record<string, string> } | null; metrics: { model: string | null; latency_ms: number; input_tokens: number | null; output_tokens: number | null; cost: { currency: string; amount: string } | null } };
type Doc = { id: string; version: number; filename: string; status: string };
const statusText: Record<string, string> = { draft: "待审核", accepted: "已确认", rejected: "已拒绝", insufficient_evidence: "证据不足" };
const input = "w-full min-w-0 rounded border border-[var(--line)] bg-[var(--panel)] p-2 text-sm";
async function request<T>(url: string, init?: RequestInit): Promise<T> {
  const response = await fetch(url, { credentials: "same-origin", ...init });
  const body = await response.json();
  if (!response.ok) throw new Error(typeof body.detail === "string" ? body.detail : `HTTP ${response.status}`);
  return body;
}
const json = (body: unknown, method = "POST") => ({ method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
const allStatements = (c: Content) => [c.objective, ...c.preconditions, ...c.steps, ...c.expected, ...c.negative_boundaries];

export function RequirementDraftsPage() {
  const { pid } = useParams();
  return <Drafts key={pid} pid={Number(pid)} />;
}

function Drafts({ pid }: { pid: number }) {
  const base = `/api/projects/${pid}/requirement-drafts`;
  const [listing, setListing] = useState<{ enabled: boolean; can_edit: boolean; items: Draft[] }>();
  const [docs, setDocs] = useState<Doc[]>([]);
  const [selectedDocs, setSelectedDocs] = useState<string[]>([]);
  const [scope, setScope] = useState("");
  const [mode, setMode] = useState("hybrid");
  const [draft, setDraft] = useState<Draft>();
  const [content, setContent] = useState<Content>();
  const [reviewed, setReviewed] = useState<string[]>([]);
  const [confirmed, setConfirmed] = useState(false);
  const [dirty, setDirty] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const load = async () => {
    const data = await request<NonNullable<typeof listing>>(base);
    setListing(data);
    if (data.enabled) setDocs((await request<{ documents: Doc[] }>(`/api/projects/${pid}/knowledge/documents`)).documents);
    return data;
  };
  const open = (item: Draft) => {
    setDraft(item); setContent("objective" in item.content ? item.content as Content : undefined);
    setReviewed(item.status === "accepted" ? Object.keys(item.review?.decisions ?? {}) : []); setConfirmed(item.status === "accepted"); setDirty(false);
  };
  useEffect(() => { void load().catch(e => setError(String(e))); }, [base]);
  const action = async (fn: () => Promise<void>) => {
    setBusy(true); setError("");
    try { await fn(); } catch (e) {
      setError(String(e));
      if (draft) void request<Draft>(`${base}/${draft.id}`).then(item => setDraft(item)).catch(() => {});
    } finally { setBusy(false); }
  };
  const modify = (next: Content) => { setContent(next); setDirty(true); setReviewed([]); setConfirmed(false); };
  const editable = Boolean(listing?.enabled && listing.can_edit && draft?.status === "draft" && !draft.sources_changed && !busy);
  const patchStatement = (item: Statement, next: Statement) => {
    if (!content) return;
    const swap = (items: Statement[]) => items.map(value => value.id === item.id ? next : value);
    modify({ ...content, objective: content.objective.id === item.id ? next : content.objective,
      preconditions: swap(content.preconditions), steps: swap(content.steps), expected: swap(content.expected), negative_boundaries: swap(content.negative_boundaries) });
  };
  const renderStatement = (item: Statement, label: string) => <div key={item.id} className="space-y-2 border-b border-[var(--line)] py-3">
    <label className="block space-y-1 text-sm"><span>{label}</span><textarea aria-label={`${label}内容`} className={input} rows={2} maxLength={1000} disabled={!editable} value={item.text} onChange={e => patchStatement(item, { ...item, text: e.target.value })} /></label>
    <label className="flex flex-wrap items-center gap-2 text-xs">依据<select aria-label={`${label}依据`} className="max-w-full rounded border border-[var(--line)] bg-[var(--panel)] p-2" disabled={!editable} value={item.basis} onChange={e => patchStatement(item, { ...item, basis: e.target.value as Statement["basis"] })}><option value="source_requirement">来源需求（待人工核对）</option><option value="model_suggestion">模型建议（待人工确认）</option></select></label>
    {item.citations.map((citation, i) => <div key={i} className="space-y-2 border-l-2 border-brand-500 pl-3">
      <select aria-label={`${label}引用来源${i + 1}`} className={input} disabled={!editable} value={citation.source_id} onChange={e => patchStatement(item, { ...item, citations: item.citations.map((c, n) => n === i ? { ...c, source_id: e.target.value } : c) })}>
        {draft?.sources.map(source => <option key={source.source_id} value={source.source_id}>{source.filename} · v{source.version} · {source.source_id.slice(0, 8)}</option>)}
      </select>
      <textarea aria-label={`${label}引用原文${i + 1}`} className={input} rows={2} maxLength={360} disabled={!editable} value={citation.quote} onChange={e => patchStatement(item, { ...item, citations: item.citations.map((c, n) => n === i ? { ...c, quote: e.target.value } : c) })} />
      {editable && <Button size="sm" variant="outline" title="移除引用" aria-label="移除引用" onClick={() => patchStatement(item, { ...item, citations: item.citations.filter((_, n) => n !== i) })}><Trash2 size={14} /></Button>}
    </div>)}
    {!item.citations.length && <p className="text-xs text-amber-700">无直接来源，须按建议人工确认</p>}
    <div className="flex flex-wrap items-center gap-3">
      {editable && item.citations.length < 4 && !!draft?.sources.length && <Button size="sm" variant="outline" title="添加引用" aria-label="添加引用" onClick={() => patchStatement(item, { ...item, citations: [...item.citations, { source_id: draft.sources[0].source_id, quote: "" }] })}><Plus size={14} /></Button>}
      <label className="flex items-start gap-2 text-xs"><input type="checkbox" disabled={!editable || dirty} checked={reviewed.includes(item.id)} onChange={e => setReviewed(e.target.checked ? [...reviewed, item.id] : reviewed.filter(id => id !== item.id))} />已人工核对该项内容及引用支持关系</label>
    </div>
  </div>;
  return <div className="min-w-0 space-y-5">
    <div className="flex flex-wrap items-center justify-between gap-3"><h1 className="text-xl font-semibold">需求测试草稿</h1><Link to={`/projects/${pid}/knowledge`} className="text-sm text-brand-700">项目知识库</Link></div>
    {error && <p role="alert" className="break-words text-sm text-red-600">{error}</p>}
    {listing && !listing.enabled && <p className="text-sm text-ink-500">草稿生成已停用，历史记录仍可查看</p>}
    {listing?.enabled && listing.can_edit && <form className="space-y-3 border-y border-[var(--line)] py-4" onSubmit={e => {
      e.preventDefault(); void action(async () => {
        const item = await request<Draft>(base, json({ scope, mode, documents: selectedDocs.map(id => ({ id, version: docs.find(doc => doc.id === id)!.version })) }));
        open(item); await load();
      });
    }}>
      <fieldset disabled={busy} className="space-y-2"><legend className="text-sm font-medium">来源文档与版本</legend>
        {!docs.some(doc => doc.status === "ready") && <p className="text-sm text-ink-500">暂无可检索文档</p>}
        {docs.filter(doc => doc.status === "ready").map(doc => <label key={doc.id} className="flex items-start gap-2 break-all text-sm"><input type="checkbox" checked={selectedDocs.includes(doc.id)} onChange={e => setSelectedDocs(e.target.checked ? [...selectedDocs, doc.id] : selectedDocs.filter(id => id !== doc.id))} />{doc.filename} · v{doc.version}</label>)}
      </fieldset>
      <label className="block space-y-1 text-sm">需求范围<textarea aria-label="需求范围" required minLength={2} maxLength={2000} className={input} rows={3} value={scope} disabled={busy} onChange={e => setScope(e.target.value)} /></label>
      <div className="flex flex-wrap items-center gap-3"><select aria-label="草稿检索模式" className="rounded border border-[var(--line)] bg-[var(--panel)] p-2 text-sm" value={mode} disabled={busy} onChange={e => setMode(e.target.value)}><option value="hybrid">混合检索</option><option value="keyword">关键词检索</option><option value="vector">向量检索</option></select><Button disabled={busy || !selectedDocs.length || selectedDocs.length > 8}><FilePlus2 size={16} />{busy ? "处理中" : "生成草稿"}</Button></div>
    </form>}
    <div className="grid min-w-0 gap-5 lg:grid-cols-[230px_minmax(0,1fr)]">
      <nav aria-label="草稿历史" className="min-w-0 space-y-1">{listing?.items.map(item => <button key={item.id} disabled={busy} aria-current={draft?.id === item.id ? "page" : undefined} className="block w-full break-words border-b border-[var(--line)] py-3 text-left text-sm" onClick={() => void action(async () => open(await request<Draft>(`${base}/${item.id}`)))}>{"name" in item.content ? String(item.content.name) : item.scope}<span className="block text-xs text-ink-500">{statusText[item.status]} · r{item.revision}</span></button>)}</nav>
      {draft && <section className="min-w-0 space-y-4">
        <h2 className="text-base font-semibold">{statusText[draft.status]} · r{draft.revision}</h2>
        <p className="whitespace-pre-wrap break-words text-sm">{draft.scope}</p>
        {draft.sources_changed && <div role="alert" className="space-y-2 text-sm text-amber-700"><p>{draft.status === "accepted" ? "来源已变化，确认时的需求快照保留" : "来源已变化，须重新检索并审核"}</p><Button variant="outline" disabled={busy || !listing?.enabled} onClick={() => { setScope(draft.scope); setSelectedDocs(draft.documents.filter(d => docs.some(doc => doc.id === d.id && doc.status === "ready")).map(d => d.id)); }}><FilePlus2 size={14} />选用当前来源版本</Button></div>}
        {content && <>
          <label className="block space-y-1 text-sm">用例名称<input aria-label="用例名称" className={input} value={content.name} maxLength={300} disabled={!editable} onChange={e => modify({ ...content, name: e.target.value })} /></label>
          {renderStatement(content.objective, "测试目标")}
          {([ ["preconditions", "前置条件"], ["steps", "操作步骤"], ["expected", "预期结果"], ["negative_boundaries", "负向边界"] ] as const).map(([key, label]) => <div key={key}>
            <h3 className="text-sm font-semibold">{label}</h3>{content[key].map((item, i) => <div key={item.id}>{renderStatement(item, `${label}${i + 1}`)}{editable && <Button variant="outline" size="sm" title={`移除${label}${i + 1}`} aria-label={`移除${label}${i + 1}`} onClick={() => modify({ ...content, [key]: content[key].filter(x => x.id !== item.id) })}><Trash2 size={14} /></Button>}</div>)}
            {editable && content[key].length < (key === "steps" ? 15 : 10) && <Button variant="outline" size="sm" title={`添加${label}`} aria-label={`添加${label}`} onClick={() => modify({ ...content, [key]: [...content[key], { id: `m${crypto.randomUUID().replace(/-/g, "")}`, text: "", basis: "model_suggestion", citations: [] }] })}><Plus size={14} /></Button>}
          </div>)}
          <label className="block space-y-1 text-sm">待确认项<textarea aria-label="待确认项" className={input} rows={3} disabled={!editable} value={content.questions.join("\n")} onChange={e => modify({ ...content, questions: e.target.value ? e.target.value.split("\n") : [] })} /></label>
          {editable && <div className="space-y-3">
            <Button variant="outline" disabled={!dirty} onClick={() => void action(async () => { await request(`${base}/${draft.id}`, json({ revision: draft.revision, content: { ...content, questions: content.questions.map(q => q.trim()).filter(Boolean) } }, "PUT")); open(await request<Draft>(`${base}/${draft.id}`)); await load(); })}><Save size={15} />保存修改</Button>
            <label className="flex items-start gap-2 text-sm"><input type="checkbox" disabled={dirty} checked={confirmed} onChange={e => setConfirmed(e.target.checked)} />确认全部内容与引用，接受已标注的建议</label>
            <Button disabled={dirty || !confirmed || !!content.questions.length || allStatements(content).some(item => !reviewed.includes(item.id))} onClick={() => void action(async () => { await request(`${base}/${draft.id}/confirm`, json({ revision: draft.revision, confirmed, decisions: Object.fromEntries(allStatements(content).map(item => [item.id, item.basis === "source_requirement" && item.citations.length ? "source_supported" : "suggestion_accepted"])) })); open(await request<Draft>(`${base}/${draft.id}`)); await load(); })}><Check size={15} />确认创建用例</Button>
          </div>}
        </>}
        {listing?.enabled && listing.can_edit && ["draft", "insufficient_evidence"].includes(draft.status) && <Button variant="outline" disabled={busy} onClick={() => void action(async () => { await request(`${base}/${draft.id}/reject?revision=${draft.revision}`, { method: "POST" }); open(await request<Draft>(`${base}/${draft.id}`)); await load(); })}><X size={15} />拒绝草稿</Button>}
        {draft.case_id && <Link className="block text-sm text-brand-700" to={`/projects/${pid}/cases`}>查看已创建用例 #{draft.case_id}</Link>}
        <details className="text-sm"><summary>需求来源快照（{draft.sources.length}）</summary>{draft.sources.map(source => <article key={source.source_id} className="space-y-1 border-b border-[var(--line)] py-3"><p className="break-all font-medium">{source.filename} · v{source.version} · {source.page ? `页 ${source.page}` : `行 ${source.line_start}–${source.line_end}`} · {source.source_id}</p><p className="whitespace-pre-wrap break-words">{source.text}</p></article>)}</details>
        <p className="break-words text-xs text-ink-500">{draft.metrics.model ?? "未调用模型"} · {draft.metrics.latency_ms} ms · token {draft.metrics.input_tokens ?? "未知"}/{draft.metrics.output_tokens ?? "未知"} · 费用 {draft.metrics.cost ? `${draft.metrics.cost.amount} ${draft.metrics.cost.currency}` : "未知"}</p>
      </section>}
    </div>
  </div>;
}
