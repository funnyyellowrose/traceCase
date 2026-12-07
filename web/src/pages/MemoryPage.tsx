import { useEffect, useState } from "react";
import { Check, Pencil, Plus, Trash2, Undo2 } from "lucide-react";
import { Link, useParams, useSearchParams } from "react-router-dom";
import { api, type Environment, type MemoryItem, type MemoryRule } from "../lib/api";
import { Button, Field, Input, Select } from "../components/ui";

const empty: MemoryRule = { environment_id: null, page: "", release: "", tag: "", control: "", kind: "open_then_select", valid_days: 30 };
const states: Record<string, string> = { draft: "草稿", approved: "已审核", revoked: "已撤销", expired: "已过期" };

export function MemoryPage() {
  const { pid } = useParams();
  return <ProjectMemory key={pid} pid={Number(pid)} />;
}

function ProjectMemory({ pid }: { pid: number }) {
  const [params] = useSearchParams();
  const resultId = Number(params.get("result")) || undefined;
  const attemptId = Number(params.get("attempt")) || undefined;
  const [data, setData] = useState<Awaited<ReturnType<typeof api.listMemory>>>();
  const [envs, setEnvs] = useState<Environment[]>([]);
  const [rule, setRule] = useState<MemoryRule | null>(resultId || attemptId ? { ...empty, kind: "separate_steps" } : null);
  const [editing, setEditing] = useState<MemoryItem>();
  const [fromReport, setFromReport] = useState(Boolean(resultId || attemptId));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const refresh = async () => setData(await api.listMemory(pid));
  useEffect(() => {
    void refresh().catch(e => setError(String(e)));
    void api.listEnvironments(pid).then(setEnvs).catch(e => setError(String(e)));
  }, [pid]);
  const act = async (fn: () => Promise<unknown>) => {
    setBusy(true); setError("");
    try { await fn(); await refresh(); }
    catch (e) { setError(String(e)); }
    finally { setBusy(false); }
  };
  return <div className="space-y-5">
    <div className="flex flex-wrap items-center justify-between gap-3">
      <h1 className="text-xl font-semibold">项目经验</h1>
      {data?.can_edit && <Button onClick={() => { setEditing(undefined); setFromReport(false); setRule(empty); }}><Plus size={16} />新增草稿</Button>}
    </div>
    {error && <p role="alert" className="break-words text-sm text-red-600">{error}</p>}
    {rule && data?.can_edit && <form className="space-y-3 border-y border-[var(--line)] py-4" onSubmit={e => {
      e.preventDefault();
      void act(async () => {
        if (fromReport && attemptId) await api.saveFailureMemory(pid, rule, attemptId);
        else await api.saveMemory(pid, rule, editing, fromReport ? resultId : undefined);
        setRule(null);
      });
    }}>
      <h2 className="text-sm font-semibold">{editing ? "编辑经验" : fromReport ? attemptId ? `从失败尝试 #${attemptId} 提取候选` : `从结果 #${resultId} 提取候选` : "新增草稿"}</h2>
      <div className="grid gap-3 sm:grid-cols-2">
        <Field label="环境"><Select value={String(rule.environment_id ?? "")} onChange={e => setRule({ ...rule, environment_id: Number(e.target.value) || null })}>
          <option value="">项目级地址（无环境）</option>{envs.map(env => <option key={env.id} value={env.id}>{env.name}{env.is_default ? " · 默认" : ""}</option>)}
        </Select></Field>
        <Field label="起始页 URL"><Input required type="url" value={rule.page} onChange={e => setRule({ ...rule, page: e.target.value })} /></Field>
        <Field label="适用版本"><Input required maxLength={40} value={rule.release} onChange={e => setRule({ ...rule, release: e.target.value })} /></Field>
        <Field label="用例标签"><Input required maxLength={40} value={rule.tag} onChange={e => setRule({ ...rule, tag: e.target.value })} /></Field>
        <Field label="控件名称"><Input required maxLength={40} value={rule.control} onChange={e => setRule({ ...rule, control: e.target.value })} /></Field>
        <Field label="经验类型"><Select disabled={fromReport && !attemptId} value={rule.kind} onChange={e => setRule({ ...rule, kind: e.target.value as MemoryRule["kind"] })}>
          <option value="open_then_select">先展开，再选择</option><option value="separate_steps">分步操作</option><option value="wait_until_visible">等待控件可见</option>
          <option value="dismiss_overlay">关闭遮挡提示层</option>
        </Select></Field>
        <Field label="有效期（天）"><Input required type="number" min={1} max={365} value={rule.valid_days} onChange={e => setRule({ ...rule, valid_days: Number(e.target.value) })} /></Field>
      </div>
      <div className="flex flex-wrap gap-2"><Button type="submit" disabled={busy}>保存草稿</Button><Button type="button" variant="outline" onClick={() => setRule(null)}>取消</Button></div>
    </form>}
    {data?.items.length === 0 && <p className="text-sm text-ink-500">暂无项目经验</p>}
    {data?.items.map(item => <article key={item.id} className="space-y-2 border-b border-[var(--line)] py-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="break-all text-sm font-semibold">{item.rule.control} · {states[item.status]} · r{item.revision}</h2>
        <div className="flex flex-wrap gap-1">
          {data.can_edit && <Button size="sm" variant="outline" title="编辑" aria-label="编辑" disabled={busy} onClick={() => { setEditing(item); setFromReport(false); setRule({ ...item.rule, valid_days: 30 }); }}><Pencil size={15} /></Button>}
          {data.can_review && item.status === "draft" && <Button size="sm" variant="outline" disabled={busy} onClick={() => void act(() => api.reviewMemory(pid, item, true))}><Check size={15} />审核通过</Button>}
          {data.can_review && item.status === "approved" && <Button size="sm" variant="outline" title="撤销" aria-label="撤销" disabled={busy} onClick={() => void act(() => api.reviewMemory(pid, item, false))}><Undo2 size={15} /></Button>}
          {data.can_review && <Button size="sm" variant="outline" title="删除" aria-label="删除" disabled={busy} onClick={() => { if (confirm(`删除经验「${item.rule.control}」？`)) void act(() => api.deleteMemory(pid, item)); }}><Trash2 size={15} /></Button>}
        </div>
      </div>
      <p className="break-words text-sm">{item.hint}</p>
      {item.strategy && <ul className="list-inside list-disc text-xs text-ink-500">{item.strategy.forbidden.map(text => <li key={text}>{text}</li>)}</ul>}
      <p className="break-all text-xs text-ink-500">{item.rule.page} · {item.rule.release} · {item.rule.tag} · {envs.find(env => env.id === item.rule.environment_id)?.name ?? (item.rule.environment_id ?? "项目级地址")}</p>
      <p className="text-xs text-ink-500">
        {item.source.kind === "manual" ? "人工录入" : <Link to={`/projects/${pid}/runs/${item.source.run_id}`}>报告候选 · 结果 #{item.source.result_id}{item.source.attempt_id && ` · 尝试 #${item.source.attempt_id}`} · 步骤 {item.source.steps?.join("、")}{item.source.failure_cluster && ` · ${item.source.failure_cluster}`}</Link>}
        {" · 到期 "}{new Date(item.expires_at).toLocaleString()}
        {item.review && ` · ${item.review.action === "approve" ? "审核" : "撤销"}：${item.review.user_id ? `用户 #${item.review.user_id}` : "本地操作者"} · ${new Date(item.review.verified_at).toLocaleString()}`}
      </p>
      {!!item.review_history?.length && <details className="text-xs text-ink-500"><summary>审核历史（{item.review_history.length}）</summary>{item.review_history.map((event, i) => <p key={i}>r{event.revision} · {event.action} · {event.user_id ? `用户 #${event.user_id}` : "本地操作者"} · {new Date(event.verified_at).toLocaleString()}</p>)}</details>}
    </article>)}
  </div>;
}
