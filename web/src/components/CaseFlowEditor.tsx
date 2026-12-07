import { useState } from "react";
import { Plus, Save, Trash2 } from "lucide-react";
import type { AssetVersion } from "../lib/delivery";

const control = "w-full min-w-0 rounded border border-[var(--line)] bg-[var(--panel)] px-3 py-2 text-sm";
const button = "inline-flex min-h-9 items-center gap-2 rounded border border-[var(--line)] px-3 py-2 text-sm disabled:opacity-40";
type Value = Record<string, unknown>;

export function CaseFlowEditor({ value, cases, update }: { value: Value; cases: AssetVersion[]; update: (key: string, next: unknown) => void }) {
  const [open, setOpen] = useState(false), [selected, setSelected] = useState<string[]>(["", ""]), [createdAction, setCreatedAction] = useState("");
  const [mode, setMode] = useState("sequential"), [parents, setParents] = useState<Record<number, number[]>>({}), [raceActions, setRaceActions] = useState(["", ""]);
  const race = mode === "competition";
  const first = cases.find(c => c.version_id === selected[0]);
  const creates = ((first?.content.actions ?? []) as Value[]).filter(a => { const input = a.approved_input as Value | undefined; return input?.action === "http_request" && input?.method === "POST" && input?.path === "/api/orders"; });
  function apply() {
    const versions = selected.map(id => cases.find(c => c.version_id === id));
    if (versions.some(v => !v) || versions.length < 2) return;
    const nodes = versions.map((version, index) => ({ key: `step${index + 1}`, role: String(version!.content.target_role),
      account_ref: version!.content.account_ref ?? null, case_version_id: version!.version_id,
      after: index ? (mode === "branch" ? [...new Set([0, ...(parents[index] ?? [])])].map(n => `step${n + 1}`) : [`step${index}`]) : [], produces: index === 0 ? { order: "object_id" } : {},
      consumes: index ? [{ producer: "step1", producer_role: String(versions[0]!.content.target_role), field: "order", type: "object_id" }] : [],
      ...(index === 0 && createdAction ? { created_order_action_id: createdAction } : {}) }));
    if (race) {
      const raceNodes = versions.map((version, index) => ({ key: `step${index + 1}`, role: String(version!.content.target_role),
        account_ref: version!.content.account_ref ?? null, case_version_id: version!.version_id,
        after: index < 2 ? [] : [`step${index - 1}`], produces: index < 2 ? { order: "object_id" } : {},
        consumes: index < 2 ? [] : [{ producer: `step${index - 1}`, producer_role: String(versions[index - 2]!.content.target_role), field: "order", type: "object_id" }] }));
      update("flow", { nodes: raceNodes, retention: [0, 1].map(index => ({ producer: `step${index + 1}`, field: "order", consumers: [`step${index + 3}`], evidence_before_handoff: true, keep_on_failure: true })),
        competition_groups: [{ key: "stock", participants: ["step1", "step2"], concurrency_goal: 2, evidence: ["request_overlap"], request_action_ids: { step1: raceActions[0], step2: raceActions[1] } }] });
    } else update("flow", { nodes, retention: [{ producer: "step1", field: "order", consumers: nodes.slice(1).map(n => n.key),
      evidence_before_handoff: true, keep_on_failure: true }], competition_groups: [] });
    setOpen(false);
  }
  return <details className="border-y border-[var(--line)] py-3"><summary className="cursor-pointer text-sm">跨角色业务流程</summary><div className="mt-3 space-y-3">
    {value.flow != null && <details><summary className="text-sm">当前流程声明</summary><pre className="max-h-64 overflow-auto whitespace-pre-wrap break-all text-xs">{JSON.stringify(value.flow, null, 2)}</pre></details>}
    <button type="button" className={button} onClick={() => { setOpen(!open); setMode("sequential"); setSelected(["", ""]); setParents({}); setRaceActions(["", ""]); setCreatedAction(""); }}><Plus size={15} />{value.flow ? "重建顺序业务链" : "新建顺序业务链"}</button>
    {open && <><label className="block text-sm">流程类型<select aria-label="流程类型" className={control} value={mode} onChange={e => { setMode(e.target.value); setSelected(e.target.value === "competition" ? ["", "", "", ""] : ["", ""]); setParents({}); setRaceActions(["", ""]); setCreatedAction(""); }}><option value="sequential">顺序业务链</option><option value="branch">共享对象分支链</option><option value="competition">双单库存竞争与独立读回</option></select></label>
      <div className="space-y-3">{selected.map((id, index) => <div key={index} className="min-w-0 space-y-2"><div className="flex min-w-0 items-end gap-2"><label className="min-w-0 flex-1 text-sm">{race ? ["竞争请求一", "竞争请求二", "请求一后续读回", "请求二后续读回"][index] : `节点 ${index + 1}`}<select aria-label={`流程节点用例 ${index + 1}`} className={control} value={id} onChange={e => { setSelected(selected.map((v, n) => n === index ? e.target.value : v)); if (index === 0) setCreatedAction(""); setRaceActions(raceActions.map((v, n) => n === index ? "" : v)); }}><option value="">选择精确用例版本</option>{cases.filter(c => c.content.schema_version === "functional-case-v2" && !c.content.flow && (!race || index < 2 || !(c.content.actions as unknown[] | undefined)?.length)).map(c => <option key={c.version_id} value={c.version_id}>{c.title} · v{c.number} · {String(c.content.target_role)}</option>)}</select></label><button type="button" className={button} title={`删除节点 ${index + 1}`} disabled={race || selected.length <= 2} onClick={() => { setSelected(selected.filter((_, n) => n !== index)); setParents({}); }}><Trash2 size={15} /></button></div>
        {mode === "branch" && index > 1 && <fieldset className="flex flex-wrap gap-3 text-sm"><legend>等待前序节点</legend>{selected.slice(1, index).map((_, n) => <label key={n}><input type="checkbox" checked={(parents[index] ?? []).includes(n + 1)} onChange={e => setParents({ ...parents, [index]: e.target.checked ? [...(parents[index] ?? []), n + 1] : (parents[index] ?? []).filter(v => v !== n + 1) })} /> 节点 {n + 2}</label>)}</fieldset>}
        {race && index < 2 && <label className="block text-sm">竞争请求<select aria-label={`竞争请求动作 ${index + 1}`} className={control} value={raceActions[index]} onChange={e => setRaceActions(raceActions.map((v, n) => n === index ? e.target.value : v))}><option value="">选择冻结请求动作</option>{((cases.find(c => c.version_id === id)?.content.actions ?? []) as Value[]).map(a => <option key={String(a.id)} value={String(a.id)}>{String(a.description ?? a.id)}</option>)}</select></label>}
      </div>)}</div>
      {!race && <button type="button" className={button} disabled={selected.length >= 20} onClick={() => setSelected([...selected, ""])}><Plus size={15} />添加节点</button>}
      {!race && <label className="block text-sm">首节点交接对象<select aria-label="流程首节点交接对象" className={control} value={createdAction} onChange={e => setCreatedAction(e.target.value)}><option value="">已绑定订单</option>{creates.map(a => <option key={String(a.id)} value={String(a.id)}>实际新建订单 · {String(a.description ?? a.id)}</option>)}</select></label>}
      <button type="button" className={button} disabled={selected.some(id => !id) || race && raceActions.some(id => !id)} onClick={apply}><Save size={15} />{mode === "sequential" ? "应用顺序流程声明" : "应用流程声明"}</button>
    </>}
  </div></details>;
}
