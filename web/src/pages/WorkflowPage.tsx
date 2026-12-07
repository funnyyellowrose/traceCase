import { useEffect, useState } from "react";
import { OperationsPanel } from "../components/OperationsPanel";
import { useParams } from "react-router-dom";
import { Check, History, Import, MessageSquare, Plus, RefreshCw, Save, X } from "lucide-react";
import { deliveryPost as post, deliveryRequest as request, deliveryStagePost, type AssetKind, type AssetVersion, type RoleContract, type Stage, type Todo, type Workflow } from "../lib/delivery";
import { ContextPreview, LifecyclePanel, QueuePanel } from "../components/WorkflowOperations";
import { MaterialPanel } from "../components/MaterialPanel";
import { RetrievalPanel } from "../components/RetrievalPanel";
import { SurveyPanel } from "../components/SurveyPanel";
import { DesignPanel } from "../components/DesignPanel";
import { AdmissionPanel } from "../components/AdmissionPanel";
import { ExecutionPanel } from "../components/ExecutionPanel";
import { DefectPanel } from "../components/DefectPanel";
import { RegressionPanel } from "../components/RegressionPanel";

const kinds: Record<AssetKind, string> = { source: "来源资料", rule: "业务规则", case: "测试用例", baseline: "测试基线" };
const roles: Record<string, string> = { requirements: "需求分析", design: "测试设计", operation: "网页操作", verification: "结果验证" };
const states: Record<string, string> = { queued: "待调度", running: "处理中", waiting_human: "待人工确认", blocked: "条件阻塞", completed: "产出完成", failed: "处理失败", cancelled: "已取消", needs_verification: "中断待核验" };
const reasons: Record<string, string> = { BROWSER_CAPABILITY_NOT_DELIVERED: "网页操作能力尚未开放", BUSINESS_VERIFIER_NOT_DELIVERED: "业务核验能力尚未开放", BUSINESS_CLARIFICATION_REQUIRED: "业务含义待确认", WORKER_LOST_RESULT_UNKNOWN: "执行中断，结果待核验" };
const eventNames: Record<string, string> = { workflow_created: "创建工作任务", stage_created: "创建阶段", stage_claimed: "领取阶段", stage_transition: "阶段状态变化", clarification_requested: "提出业务澄清", clarification_answered: "保存人工回答", tool_admitted: "调用范围内工具", action_intent: "保存动作意图", action_human_resolution: "人工核验动作", recovery_human_decision: "人工处理中断", dispatch_created: "创建派发", queue_fixture_started: "协议夹具开始", queue_fixture_completed: "协议夹具完成", model_call_reserved: "预占模型预算", model_call_settled: "结算模型预算", cancel_requested: "请求取消" };
const toolNames: Record<string, string> = { "version.read": "读取任务绑定版本", "clarification.request": "提出范围内澄清", "source.read": "分段补读来源原文", "knowledge.search": "检索任务授权资料" };
const control = "w-full min-w-0 rounded border border-[var(--line)] bg-[var(--panel)] px-3 py-2 text-sm";
const button = "inline-flex min-h-9 items-center justify-center gap-2 rounded border border-[var(--line)] px-3 py-2 text-sm hover:bg-[var(--panel2)] disabled:opacity-40";
const primary = `${button} bg-brand-600 text-white hover:bg-brand-700`;

function textOf(asset: AssetVersion) {
  if (["functional-case-v1", "functional-case-v2"].includes(String(asset.content.schema_version))) return JSON.stringify(asset.content, null, 2);
  if (typeof asset.content.text === "string") return asset.content.text;
  return [asset.content.preconditions, asset.content.prompt, asset.content.expected].filter(Boolean).join("\n\n") || JSON.stringify(asset.content, null, 2);
}

export function WorkflowPage() {
  const { pid } = useParams();
  const base = `/api/projects/${pid}/delivery`;
  const [tab, setTab] = useState("assets");
  const [assets, setAssets] = useState<AssetVersion[]>([]);
  const [flows, setFlows] = useState<Workflow[]>([]);
  const [contracts, setContracts] = useState<RoleContract[]>([]);
  const [editable, setEditable] = useState(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [kind, setKind] = useState<AssetKind>("source");
  const [title, setTitle] = useState("");
  const [text, setText] = useState("");
  const [clauses, setClauses] = useState<{ id: string; text: string }[]>([]);
  const [deps, setDeps] = useState<string[]>([]);
  const [editing, setEditing] = useState<AssetVersion | null>(null);
  const [showEditor, setShowEditor] = useState(false);
  const [history, setHistory] = useState<AssetVersion[]>([]);
  const [selected, setSelected] = useState<AssetVersion | null>(null);
  const [reviewed, setReviewed] = useState(false);
  const [reviewReason, setReviewReason] = useState("");
  const [flowName, setFlowName] = useState("");
  const [flowInputs, setFlowInputs] = useState<string[]>([]);
  const [flowId, setFlowId] = useState("");
  const [role, setRole] = useState("requirements");
  const [stageInputs, setStageInputs] = useState<string[]>([]);
  const [limits, setLimits] = useState({ max_calls: 10, max_tokens: 16000, max_steps: 30, minutes: 1440 });
  const [totalLimits, setTotalLimits] = useState({ max_calls: 40, max_tokens: 128000, max_steps: 200, minutes: 1440 });
  const [questionStage, setQuestionStage] = useState<Stage | null>(null);
  const [question, setQuestion] = useState("");
  const [answers, setAnswers] = useState<Record<string, string>>({});
  const [evidence, setEvidence] = useState<Record<string, string>>({});
  const currentFlow = flows.find(f => f.id === flowId) ?? flows[0];

  const refresh = async () => {
    const [a, f, c] = await Promise.all([
      request<{ items: AssetVersion[]; can_edit: boolean }>(`${base}/assets`),
      request<{ items: Workflow[] }>(`${base}/workflows`),
      request<{ roles: RoleContract[] }>(`${base}/contracts`),
    ]);
    setAssets(a.items); setEditable(a.can_edit); setFlows(f.items.map(item => ({ ...item, budgets: item.budgets ?? [] }))); setContracts(c.roles);
  };
  useEffect(() => {
    setAssets([]); setFlows([]); setSelected(null); setHistory([]); setShowEditor(false);
    setFlowId(""); setFlowInputs([]); setStageInputs([]); setQuestionStage(null); setError("");
    refresh().catch(e => setError((e as Error).message));
  }, [base]);

  const mutate = async (action: () => Promise<unknown>) => {
    setBusy(true); setError("");
    try { await action(); await refresh(); } catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  };
  const toggle = (values: string[], id: string) => values.includes(id) ? values.filter(v => v !== id) : [...values, id];
  const choices = (values: string[], update: (next: string[]) => void, available: AssetVersion[]) => <div className="max-h-48 space-y-2 overflow-y-auto border-y border-[var(--line)] py-3">
    {available.length === 0 && <p className="text-sm text-ink-500">暂无可选版本</p>}
    {available.map(a => <label key={a.version_id} className="flex items-start gap-2 text-sm"><input type="checkbox" className="mt-1 shrink-0" checked={values.includes(a.version_id)} onChange={() => update(toggle(values, a.version_id))} /><span className="min-w-0 break-words">{a.title} <span className="text-ink-500">v{a.number} · {kinds[a.kind]}{a.review?.decision === "approved" ? " · 已确认" : ""}</span></span></label>)}
  </div>;
  const openAsset = async (asset: AssetVersion) => {
    setError(""); setReviewed(false); setReviewReason(""); setSelected(asset);
    try { setHistory((await request<{ items: AssetVersion[] }>(`${base}/assets/${asset.asset_id}/versions`)).items); }
    catch (e) { setError((e as Error).message); }
  };
  const beginEdit = (asset: AssetVersion | null) => {
    setEditing(asset); setKind(asset?.kind ?? "source"); setTitle(asset?.title ?? "");
    setText(asset ? textOf(asset) : ""); setClauses((asset?.content.coverage_obligations ?? []) as { id: string; text: string }[]); setDeps(asset?.dependencies ?? []); setShowEditor(true);
  };
  const purpose = (a: AssetVersion) => ({ source: "source_review", rule: "rule_confirmation", case: "case_review", baseline: "baseline_review" })[a.kind];
  const review = (decision: string) => selected && mutate(async () => {
    await post(`${base}/versions/${selected.version_id}/reviews`, { expected_revision: selected.number, purpose: purpose(selected), decision, reason: reviewReason, ...(decision === "approved" && selected.content.schema_version === "functional-case-v2" ? { coverage_sha256: selected.coverage_review?.sha256 } : {}) }, true);
    const updated = await request<AssetVersion>(`${base}/versions/${selected.version_id}`);
    await openAsset(updated);
  });
  const answer = (todo: Todo) => currentFlow && mutate(() => {
    const task = currentFlow.stages.find(t => t.id === todo.stage_id)!;
    return post(`${base}/todos/${todo.id}/answers`, { expected_revision: todo.revision, expected_stage_revision: task.revision, answer: answers[todo.id] }, true);
  });

  return <div className="min-w-0 space-y-5 text-ink-900">
    <header className="flex flex-wrap items-center justify-between gap-3"><h1 className="text-2xl font-semibold">测试工作流</h1><button className={button} title="刷新" aria-label="刷新工作流" disabled={busy} onClick={() => void mutate(refresh)}><RefreshCw size={16} /></button></header>
    <nav className="flex flex-wrap gap-x-5 gap-y-3 border-b border-[var(--line)]" aria-label="工作流视图">{[["assets", "测试资产"], ["materials", "需求资料"], ["retrieval", "资料检索"], ["survey", "网页勘察"], ["design", "分析与设计"], ["admission", "执行准入"], ["execution", "执行与核验"], ["defects", "缺陷与复测"], ["regression", "变更与回归"], ["tasks", "工作任务"], ["contracts", "角色能力"], ["recycle", "回收站"], ["queue", "任务队列"], ["operations", "运营管理"]].map(([value, label]) => <button key={value} className={`shrink-0 border-b-2 pb-3 text-sm ${tab === value ? "border-brand-600 text-brand-700" : "border-transparent text-ink-500"}`} aria-current={tab === value ? "page" : undefined} onClick={() => setTab(value)}>{label}</button>)}</nav>
    {error && <div role="alert" className="break-words border-l-2 border-red-500 px-3 py-2 text-sm text-red-600">{error}</div>}
    {tab === "materials" && <MaterialPanel key={base} base={base} assets={assets} editable={editable} onChanged={refresh} />}
    {tab === "retrieval" && <RetrievalPanel key={base} base={base} assets={assets} editable={editable} />}
    {tab === "survey" && <SurveyPanel key={base} base={base} assets={assets} editable={editable} />}
    {tab === "design" && <DesignPanel key={base} base={base} assets={assets} editable={editable} onChanged={refresh} onNavigate={setTab} />}
    {tab === "admission" && <AdmissionPanel key={base} base={base} assets={assets} editable={editable} onChanged={refresh} />}
    {tab === "execution" && <ExecutionPanel key={base} base={base} assets={assets} editable={editable} onNavigate={setTab} />}
    {tab === "defects" && <DefectPanel key={base} base={base} editable={editable} assets={assets} />}
    {tab === "regression" && <RegressionPanel key={base} base={base} editable={editable} />}
    {tab === "assets" && <>
      <div className="flex flex-wrap justify-between gap-3"><span className="text-sm text-ink-500">{assets.length} 项资产</span>{editable && <div className="flex flex-wrap gap-2"><button className={button} disabled={busy} onClick={() => void mutate(() => post(`${base}/legacy-import`, {}))}><Import size={15} />导入旧资产</button><button className={primary} onClick={() => beginEdit(null)}><Plus size={15} />新建资产</button></div>}</div>
      {showEditor && <form className="space-y-3 border-y border-[var(--line)] py-5" onSubmit={e => { e.preventDefault(); void mutate(async () => {
        const body = { title, content: ["functional-case-v1", "functional-case-v2"].includes(String(editing?.content.schema_version)) ? JSON.parse(text) : { ...editing?.content, text, ...(kind === "rule" ? { coverage_obligations: clauses } : {}) }, dependencies: deps };
        const saved = await post<AssetVersion>(editing ? `${base}/assets/${editing.asset_id}/versions` : `${base}/assets`, editing ? { ...body, expected_revision: editing.current_revision } : { ...body, kind });
        setShowEditor(false); await openAsset(saved);
      }); }}>
        <div className="grid gap-3 sm:grid-cols-[10rem_1fr]"><label className="space-y-1 text-sm"><span>资产类型</span><select aria-label="资产类型" className={control} value={kind} disabled={!!editing} onChange={e => { setKind(e.target.value as AssetKind); setDeps([]); }}>{Object.entries(kinds).map(([key, name]) => <option key={key} value={key}>{name}</option>)}</select></label><label className="space-y-1 text-sm"><span>标题</span><input aria-label="资产标题" className={control} required maxLength={300} value={title} onChange={e => setTitle(e.target.value)} /></label></div>
        <label className="block space-y-1 text-sm"><span>正文</span><textarea aria-label="资产正文" className={control} required rows={7} maxLength={100000} value={text} onChange={e => setText(e.target.value)} /></label>
        {kind === "rule" && <fieldset className="space-y-3"><legend className="text-sm">覆盖条款</legend>{clauses.map((clause, index) => <div key={index} className="grid min-w-0 gap-2 sm:grid-cols-[8rem_1fr_auto]"><input aria-label={`条款标识 ${index + 1}`} required className={control} value={clause.id} onChange={e => setClauses(clauses.map((c, i) => i === index ? { ...c, id: e.target.value } : c))} /><textarea aria-label={`条款正文 ${index + 1}`} required className={control} value={clause.text} onChange={e => setClauses(clauses.map((c, i) => i === index ? { ...c, text: e.target.value } : c))} /><button type="button" aria-label={`删除条款 ${index + 1}`} title="删除条款" className={button} onClick={() => setClauses(clauses.filter((_, i) => i !== index))}><X size={15} /></button></div>)}<button type="button" className={button} onClick={() => setClauses([...clauses, { id: "", text: "" }])}><Plus size={15} />添加条款</button></fieldset>}
        {kind !== "source" && <fieldset><legend className="mb-2 text-sm">来源版本</legend>{choices(deps, setDeps, assets.filter(a => a.asset_id !== editing?.asset_id && (kind === "rule" ? a.kind === "source" : kind === "case" ? ["rule", "source"].includes(a.kind) : a.kind !== "baseline")))}</fieldset>}
        <div className="flex gap-2"><button className={primary} disabled={busy || (kind !== "source" && !deps.length)}><Save size={15} />{editing ? "保存新版本" : "保存草稿"}</button><button type="button" className={button} onClick={() => setShowEditor(false)}><X size={15} />取消</button></div>
      </form>}
      <div className="divide-y divide-[var(--line)] border-y border-[var(--line)]">{assets.length === 0 && <p className="py-8 text-sm text-ink-500">暂无测试资产</p>}{assets.map(a => <div key={a.asset_id} className="flex flex-wrap items-center gap-3 py-3"><button className="min-w-0 flex-1 basis-40 text-left" onClick={() => void openAsset(a)}><span className="block break-words text-sm font-medium">{a.title}</span><span className="text-xs text-ink-500">{kinds[a.kind]} · v{a.number} · {a.review ? a.review.decision === "approved" ? "已确认" : "未通过" : a.origin === "legacy_import" ? "导入待复核" : "待审核"}</span></button><button className={button} aria-label={`查看 ${a.title} 的版本`} title="查看版本" onClick={() => void openAsset(a)}><History size={15} /></button>{editable && <button className={button} disabled={busy} onClick={() => beginEdit(a)}>编辑</button>}</div>)}</div>
      {selected && <section className="space-y-3 border-t border-[var(--line)] pt-5">
        <div className="flex flex-wrap items-start justify-between gap-3"><h2 className="break-words text-lg font-semibold">{selected.title} · v{selected.number}</h2><select aria-label="历史版本" className={`${control} sm:w-48`} value={selected.version_id} onChange={e => { const a = history.find(v => v.version_id === e.target.value)!; setSelected(a); setReviewed(false); setReviewReason(""); }}>{history.map(a => <option key={a.version_id} value={a.version_id}>v{a.number}{a.is_current ? " · 最新" : " · 历史"}</option>)}</select></div>
        <p className="text-xs text-ink-500">{kinds[selected.kind]} · {selected.dependencies.length} 项来源 · {selected.review ? `审核人 ${selected.review.actor}` : "尚未审核"}</p>
        <div className="whitespace-pre-wrap break-words border-l-2 border-[var(--line)] pl-4 text-sm leading-6">{textOf(selected)}</div>
        {!!selected.dependencies.length && <div className="space-y-1 text-sm">{selected.dependencies.map(id => <button key={id} className="block max-w-full break-all text-left text-brand-700 underline" onClick={() => void mutate(async () => { const a = await request<AssetVersion>(`${base}/versions/${id}`); await openAsset(a); })}>{assets.find(a => a.version_id === id)?.title ?? `历史来源 ${id.slice(0, 8)}`}</button>)}</div>}
        {selected.coverage_review && <details open><summary className="text-sm">条款覆盖审核依据</summary><pre className="max-h-96 overflow-auto whitespace-pre-wrap break-all text-xs">{JSON.stringify(selected.coverage_review, null, 2)}</pre></details>}
        {selected.review && <p className="whitespace-pre-wrap break-words text-sm text-ink-500">审核意见：{selected.review.reason}</p>}
        {editable && selected.is_current && !selected.review && <div className="space-y-3 border-t border-[var(--line)] pt-4"><label className="flex gap-2 text-sm"><input type="checkbox" checked={reviewed} onChange={e => setReviewed(e.target.checked)} />已核对正文与来源</label><label className="block space-y-1 text-sm"><span>审核意见</span><textarea aria-label="审核意见" className={control} rows={2} value={reviewReason} onChange={e => setReviewReason(e.target.value)} /></label><div className="flex gap-2"><button className={primary} disabled={busy || !reviewed || !reviewReason.trim()} onClick={() => void review("approved")}><Check size={15} />确认当前版本</button><button className={button} disabled={busy || !reviewReason.trim()} onClick={() => void review("rejected")}><X size={15} />退回修改</button></div></div>}
      </section>}
    </>}
    {tab === "tasks" && <>
      {editable && <form className="space-y-3 border-y border-[var(--line)] py-4" onSubmit={e => { e.preventDefault(); void mutate(async () => { const saved = await deliveryStagePost<Workflow>(`${base}/workflows`, { name: flowName, input_versions: flowInputs }, totalLimits); setFlowId(saved.id); setFlowName(""); setFlowInputs([]); }); }}><label className="block space-y-1 text-sm"><span>任务名称</span><input aria-label="工作任务名称" className={control} required maxLength={300} value={flowName} onChange={e => setFlowName(e.target.value)} /></label><fieldset><legend className="mb-2 text-sm">任务依据</legend>{choices(flowInputs, setFlowInputs, assets)}</fieldset><fieldset><legend className="mb-2 text-sm">工作任务总预算</legend><div className="grid grid-cols-2 gap-3 sm:grid-cols-4">{([["max_calls", "总调用上限", 1000], ["max_tokens", "总 Token 上限", 10000000], ["max_steps", "总工具步骤上限", 10000], ["minutes", "总有效期（分钟）", 43200]] as const).map(([field, label, maximum]) => <label key={field} className="space-y-1 text-sm">{label}<input aria-label={label} type="number" min={1} max={maximum} required className={control} value={totalLimits[field]} onChange={e => setTotalLimits({ ...totalLimits, [field]: Number(e.target.value) })} /></label>)}</div></fieldset><button className={primary} disabled={busy || !flowInputs.length}><Plus size={15} />创建工作任务</button></form>}
      {flows.length === 0 && <p className="py-6 text-sm text-ink-500">暂无工作任务</p>}
      {currentFlow && <>
        <label className="block space-y-1 text-sm"><span>工作任务</span><select aria-label="选择工作任务" className={control} value={currentFlow.id} onChange={e => { setFlowId(e.target.value); setQuestionStage(null); }}>{flows.map(f => <option key={f.id} value={f.id}>{f.name}</option>)}</select></label>
        {editable && <form className="space-y-3 border-y border-[var(--line)] py-4" onSubmit={e => {
          e.preventDefault();
          void mutate(async () => {
            await deliveryStagePost(`${base}/workflows/${currentFlow.id}/stages`, {
              role, mode: role === "requirements" ? "analyze" : "design", input_versions: stageInputs,
            }, limits, currentFlow.budgets.find(b => b.scope === "workflow")?.limits.deadline);
            setStageInputs([]);
          });
        }}>
          <label className="block space-y-1 text-sm"><span>阶段角色</span>
            <select aria-label="阶段角色" className={control} value={role} onChange={e => { setRole(e.target.value); setStageInputs([]); }}>
              <option value="requirements">需求分析</option><option value="design">测试设计</option>
            </select>
          </label>
          <fieldset><legend className="mb-2 text-sm">阶段输入</legend>{choices(stageInputs, setStageInputs, assets.filter(a => role === "requirements" ? a.kind === "source" : a.kind === "rule" && a.review?.decision === "approved"))}</fieldset>
          <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
            {([
              ["max_calls", "模型调用上限", 1000], ["max_tokens", "Token 上限", 10000000],
              ["max_steps", "工具步骤上限", 10000], ["minutes", "有效期（分钟）", 43200],
            ] as const).map(([field, label, maximum]) => <label key={field} className="space-y-1 text-sm">
              <span>{label}</span><input aria-label={label} type="number" min={1} max={maximum} step={1} required
                className={control} value={limits[field]} onChange={e => setLimits({ ...limits, [field]: Number(e.target.value) })} />
            </label>)}
          </div>
          <button className={button} disabled={busy || !stageInputs.length}><Plus size={15} />添加阶段</button>
        </form>}
        {!!currentFlow.budgets.length && <section className="border-y border-[var(--line)] py-3"><h2 className="mb-2 text-base font-semibold">预算使用</h2>{currentFlow.budgets.map(b => <p key={b.stage_id ?? "workflow"} className="break-words py-1 text-sm text-ink-500">{b.scope === "workflow" ? "整个工作任务" : `阶段 ${b.stage_id?.slice(0, 8)}`} · 调用 {b.calls} / {b.limits.max_calls} · Token {b.tokens} / {b.limits.max_tokens} · 预占 {b.reserved_tokens}</p>)}</section>}
        <div className="divide-y divide-[var(--line)]">{currentFlow.stages.map(task => <article key={task.id} className="space-y-3 py-4"><div className="flex flex-wrap items-center justify-between gap-2"><h3 className="text-sm font-semibold">{roles[task.role]} · {states[task.state]}</h3><span className="text-xs text-ink-500">修订 {task.revision} · 尝试 {task.attempt}</span></div>{task.reason && <p className="text-sm text-ink-500">{reasons[task.reason] ?? task.reason}</p>}{editable && ["queued", "blocked"].includes(task.state) && <button className={button} disabled={busy} onClick={() => { setQuestionStage(task); setQuestion(""); }}><MessageSquare size={15} />提出澄清</button>}{task.output && <pre className="whitespace-pre-wrap break-words text-sm">{JSON.stringify(task.output.content, null, 2)}</pre>}
          {editable && <ContextPreview key={task.id} base={base} stageId={task.id} />}
          {task.state === "needs_verification" && editable && <div className="space-y-2"><label className="block text-sm">核验依据<textarea className={control} rows={2} value={evidence[task.id] ?? ""} onChange={e => setEvidence({ ...evidence, [task.id]: e.target.value })} /></label><div className="flex flex-wrap gap-2">{["resume", "abandon"].map(decision => <button key={decision} className={button} disabled={busy || !evidence[task.id]?.trim()} onClick={() => void mutate(() => post(`${base}/stages/${task.id}/recovery`, { expected_revision: task.revision, decision, evidence_refs: [evidence[task.id]] }))}>{decision === "resume" ? "核验后恢复" : "放弃任务并保留隔离"}</button>)}</div></div>}
        </article>)}</div>
        {questionStage && <form className="space-y-3 border-y border-[var(--line)] py-4" onSubmit={e => { e.preventDefault(); void mutate(async () => { await post(`${base}/stages/${questionStage.id}/clarifications`, { expected_revision: questionStage.revision, question, impact_versions: questionStage.contract.input_versions.map(v => v.version_id), candidates: [] }, true); setQuestionStage(null); }); }}><label className="block space-y-1 text-sm"><span>待澄清问题</span><textarea aria-label="待澄清问题" className={control} rows={3} required value={question} onChange={e => setQuestion(e.target.value)} /></label><div className="flex gap-2"><button className={primary} disabled={busy}><Save size={15} />保存待办</button><button type="button" className={button} onClick={() => setQuestionStage(null)}>取消</button></div></form>}
        <section className="space-y-3 border-t border-[var(--line)] pt-4"><h2 className="text-base font-semibold">人工待办</h2>{currentFlow.todos.length === 0 && <p className="text-sm text-ink-500">暂无待办</p>}{currentFlow.todos.map(todo => <div key={todo.id} className="space-y-2 border-b border-[var(--line)] py-3"><p className="whitespace-pre-wrap break-words text-sm font-medium">{todo.question}</p>{todo.candidates.map((candidate, i) => <p className="text-sm text-ink-500" key={i}>{candidate}</p>)}{todo.state === "open" && todo.kind === "clarification" && editable ? <><label className="block text-sm">澄清回答<textarea aria-label={`澄清回答 ${todo.id}`} className={control} rows={3} value={answers[todo.id] ?? ""} onChange={e => setAnswers({ ...answers, [todo.id]: e.target.value })} /></label><button className={primary} disabled={busy || !answers[todo.id]?.trim()} onClick={() => void answer(todo)}><Check size={15} />提交回答</button></> : <p className="whitespace-pre-wrap break-words text-sm text-ink-500">{todo.state === "open" ? "待核验处理" : `已处理 · ${todo.answer?.actor ?? ""} · ${todo.answer?.text ?? todo.answer?.decision ?? ""}`}</p>}</div>)}</section>
        {!!currentFlow.actions.length && <section className="space-y-3 border-t border-[var(--line)] pt-4"><h2 className="text-base font-semibold">动作核验</h2>{currentFlow.actions.map(a => <div key={a.id} className="space-y-2 border-b border-[var(--line)] py-3"><p className="break-words text-sm">{a.action_key} · {a.state} · {a.protected ? "对象隔离中" : "已核验"}</p>{editable && ["intent", "unknown"].includes(a.state) && <><textarea aria-label={`动作核验依据 ${a.action_key}`} className={control} rows={2} value={evidence[a.id] ?? ""} onChange={e => setEvidence({ ...evidence, [a.id]: e.target.value })} /><div className="flex flex-wrap gap-2">{[["performed", "已发生"], ["not_performed", "未发生"], ["abandon", "放弃并保留隔离"]].map(([decision, label]) => <button key={decision} className={button} disabled={busy || (decision !== "abandon" && !evidence[a.id]?.trim())} onClick={() => void mutate(() => post(`${base}/actions/${a.id}/resolution`, { expected_revision: a.revision, decision, evidence_refs: evidence[a.id]?.trim() ? [evidence[a.id]] : [] }))}>{label}</button>)}</div></>}</div>)}</section>}
        <section className="border-t border-[var(--line)] pt-4"><div className="flex flex-wrap justify-between gap-2"><h2 className="text-base font-semibold">操作记录</h2>{editable && <button className={button} disabled={busy} onClick={() => void mutate(() => post(`${base}/workflows/${currentFlow.id}/reconcile`, {}))}><RefreshCw size={15} />核对中断任务</button>}</div><ol className="mt-3 space-y-2">{currentFlow.events.map(e => <li key={e.id} className="flex flex-wrap gap-x-3 gap-y-1 border-b border-[var(--line)] py-2 text-xs text-ink-500"><span>{new Date(e.created_at).toLocaleString()}</span><span className="break-all">{eventNames[e.event] ?? "工作流操作"}</span><span>{e.actor}</span></li>)}</ol></section>
      </>}
    </>}
    {tab === "contracts" && <div className="divide-y divide-[var(--line)] border-y border-[var(--line)]">{contracts.map(c => <section key={c.role} className="space-y-3 py-5"><h2 className="text-base font-semibold">{roles[c.role]}</h2><p className="text-sm text-ink-500">{c.runtime_ready ? "已开放" : "运行入口尚未开放"}</p><ul className="space-y-1 text-sm">{c.capabilities.map(cap => <li key={cap.name} className="break-all">{toolNames[cap.name] ?? cap.name} · v{cap.version}</li>)}{c.capabilities.length === 0 && <li className="text-ink-500">暂无已安装工具</li>}</ul></section>)}</div>}
    {tab === "recycle" && <LifecyclePanel key={base} base={base} assets={assets} editable={editable} onChanged={refresh} />}
    {tab === "queue" && <QueuePanel key={base} base={base} flows={flows} editable={editable} onChanged={refresh} />}
    {tab === "operations" && <OperationsPanel key={base} base={base} />}
  </div>;
}
