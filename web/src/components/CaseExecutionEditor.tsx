import { Plus, Trash2 } from "lucide-react";
import { useEffect, useState } from "react";
import { deliveryRequest as request } from "../lib/delivery";

const control = "w-full min-w-0 rounded border border-[var(--line)] bg-[var(--panel)] px-3 py-2 text-sm";
const button = "inline-flex h-9 items-center gap-2 rounded border border-[var(--line)] px-3 text-sm";
type Value = Record<string, unknown>;
const labels: Record<string, string> = { initial_state: "初始业务状态", target_action: "被测动作", quantity: "数量", stock: "库存", order_count: "订单数量", reserved_quantity: "已有占用", product_active: "商品启用", customer_active: "客户启用", line_quantities: "各明细数量", stock_per_product: "各商品库存", prices: "各商品价格（分）", selector: "页面选择器", object: "业务对象", field: "字段", operation: "比较方式", source: "证据来源", action_id: "关联动作", path: "字段路径", body: "请求内容", method: "请求方法", request_key: "幂等请求键", namespace: "数据范围", customer_id: "客户", product_id: "商品", revision: "修订号", action: "操作", lines: "订单明细" };

const emptyValues: Record<string, () => unknown> = { string: () => "", number: () => 0, boolean: () => false, object: () => ({}), array: () => [], null: () => null };
const typeLabels: Record<string, string> = { string: "文字", number: "数字", boolean: "是/否", object: "字段组", array: "列表", null: "空值" };

function AddField({ name, value, change }: { name: string; value: Value | unknown[]; change: (v: unknown) => void }) {
  const [key, setKey] = useState(""), [kind, setKind] = useState("string");
  const isList = Array.isArray(value);
  const valid = isList || (!!key.trim() && !Object.prototype.hasOwnProperty.call(value, key.trim()) && !["__proto__", "constructor", "prototype"].includes(key.trim()));
  return <div className="flex min-w-0 flex-wrap items-center gap-2">
    {!isList && <input className={`${control} flex-1 basis-32`} aria-label={`${name}新增字段名`} value={key} onChange={e => setKey(e.target.value)} />}
    <select className={`${control} max-w-32`} aria-label={`${name}新增值类型`} value={kind} onChange={e => setKind(e.target.value)}>{Object.entries(typeLabels).map(([k, label]) => <option key={k} value={k}>{label}</option>)}</select>
    <button type="button" className={button} disabled={!valid} aria-label={`${name}新增${isList ? "项目" : "字段"}`} onClick={() => { change(isList ? [...value, emptyValues[kind]()] : { ...value, [key.trim()]: emptyValues[kind]() }); setKey(""); }}><Plus size={15} />{isList ? "项目" : "字段"}</button>
  </div>;
}

function Fields({ value, change, name }: { value: unknown; change: (v: unknown) => void; name: string }) {
  const kind = value === null || value === undefined ? "null" : Array.isArray(value) ? "array" : typeof value;
  return <div className="min-w-0 space-y-1"><FieldValue value={value} change={change} name={name} /><details><summary className="cursor-pointer text-xs text-[var(--muted)]">值类型</summary><select className={control} aria-label={`${name}值类型`} value={kind} onChange={e => change(emptyValues[e.target.value]())}>{Object.entries(typeLabels).map(([k, label]) => <option key={k} value={k}>{label}</option>)}</select></details></div>;
}

function FieldValue({ value, change, name }: { value: unknown; change: (v: unknown) => void; name: string }) {
  const label = name.split(" · ").slice(-1)[0];
  if (typeof value === "boolean") return <label className="flex gap-2 text-sm"><input type="checkbox" aria-label={name} checked={value} onChange={e => change(e.target.checked)} />{label}</label>;
  if (typeof value === "number") return <label className="block text-sm">{label}<input className={control} aria-label={name} type="number" step={Number.isInteger(value) ? 1 : "any"} value={value} onChange={e => { if (e.target.value !== "" && Number.isFinite(e.target.valueAsNumber)) change(e.target.valueAsNumber); }} /></label>;
  if (typeof value === "string") return <label className="block text-sm">{label}<input className={control} aria-label={name} value={value} onChange={e => change(e.target.value)} /></label>;
  if (Array.isArray(value)) return <fieldset className="min-w-0 space-y-2 sm:border-l sm:border-[var(--line)] sm:pl-3"><legend className="text-sm">{label}</legend>{value.map((item, index) => <div className="min-w-0 space-y-1" key={index}><div className="flex justify-end"><button type="button" className={button} title={`删除${name} ${index + 1}`} onClick={() => change(value.filter((_, n) => n !== index))}><Trash2 size={15} /></button></div><Fields value={item} name={`${name} ${index + 1}`} change={next => change(value.map((v, n) => n === index ? next : v))} /></div>)}{value.length > 0 && <button type="button" className={button} onClick={() => change([...value, structuredClone(value[value.length - 1])])}><Plus size={15} />复制项目</button>}<AddField name={name} value={value} change={change} /></fieldset>;
  if (value && typeof value === "object") return <fieldset className="min-w-0 space-y-2 sm:border-l sm:border-[var(--line)] sm:pl-3"><legend className="text-sm">{label}</legend>{Object.entries(value).map(([key, item]) => <div className="min-w-0 space-y-1" key={key}><div className="flex justify-end"><button type="button" className={button} title={`删除${name}字段${key}`} onClick={() => change(Object.fromEntries(Object.entries(value).filter(([k]) => k !== key)))}><Trash2 size={15} /></button></div><Fields name={`${name} · ${labels[key] ?? key}`} value={item} change={next => change({ ...value, [key]: next })} /></div>)}<AddField name={name} value={value as Value} change={change} /></fieldset>;
  return <span className="text-sm">{name}：空值</span>;
}

function nextId(rows: Value[], prefix: string, field = "id") {
  let index = rows.length + 1;
  while (rows.some(row => row[field] === `${prefix}_${index}`)) index++;
  return `${prefix}_${index}`;
}

type Target = { id: string; enabled: boolean; environment_id: number; configuration: { adapter: string; build_id: string }; capabilities: { kind: string; name: string; version: string }[] };
type Environment = { id: number; name: string; target: { id: string; accounts: { reference: string; role: string }[] } | null };

export function CaseExecutionEditor({ value, update, base }: { value: Value; update: (key: string, next: unknown) => void; base?: string }) {
  const [targets, setTargets] = useState<Target[]>([]), [envs, setEnvs] = useState<Environment[]>([]), [targetId, setTargetId] = useState(""), [error, setError] = useState("");
  useEffect(() => { let current = true; if (base) void Promise.all([request<{ items: Target[] }>(`${base}/execution-targets`), request<{ items: Environment[] }>(`${base}/environments`)]).then(([t, e]) => { if (current) { setTargets(t.items.filter(t => t.enabled)); setEnvs(e.items); } }).catch(e => { if (current) setError(e.message); }); return () => { current = false; }; }, [base]);
  const target = targets.find(t => t.id === targetId);
  const accounts = envs.find(e => e.id === target?.environment_id)?.target?.accounts.filter(a => a.role === value.target_role) ?? [];
  const needs = (value.capabilities ?? []) as Value[];
  const actions = (value.actions ?? []) as Value[];
  const assertions = (value.assertions ?? []) as Value[];
  const [assertionType, setAssertionType] = useState("business_field");
  function addAssertion() {
    const resultOrders = { source: "result_facts", path: ["raw", "orders"] };
    const initialOrders = { source: "initial_facts", path: ["raw", "orders"] };
    const options: Record<string, Value> = {
      business_field: { parameters: { object: "$object", field: "state" }, expected: "" },
      page_text: { parameters: { selector: "" }, expected: "" },
      element_exists: { parameters: { selector: "" }, expected: true },
      url: { parameters: {}, expected: "" },
      structured: { parameters: { operation: "count", left: { source: "result_facts", path: ["raw", "orders"] } }, expected: 0 },
      authenticated_identity: { parameters: { operation: "json_equal", left: { source: "result_identity", path: ["username"] } }, expected: "" },
      unauthenticated_identity: { parameters: { operation: "json_equal", left: { source: "result_identity", path: [] } }, expected: null },
      json_equal: { parameters: { operation: "json_equal", left: { source: "action_response", action_id: "", path: [] }, right: { source: "action_response", action_id: "", path: [] } }, expected: true },
      unique: { parameters: { operation: "unique", left: resultOrders, field: "id", where: {} }, expected: true },
      unchanged: { parameters: { operation: "unchanged", left: initialOrders, right: resultOrders }, expected: true },
      delta: { parameters: { operation: "delta", left: { source: "initial_facts", path: ["object", "total"] }, right: { source: "result_facts", path: ["object", "total"] } }, expected: 0 },
      contains: { parameters: { operation: "contains", left: resultOrders, where: {} }, expected: {} },
      inventory_balanced: { parameters: { operation: "inventory_balanced", left: { source: "result_facts", path: ["raw"] } }, expected: true },
      list_complete: { parameters: { operation: "list_complete", left: { source: "page_collection", action_id: "", path: [] }, right: resultOrders }, expected: true },
    };
    const structured = !["business_field", "page_text", "element_exists", "url"].includes(assertionType);
    const responseEvidence = ((actions[0]?.evidence_required ?? ["write"]) as string[])[0] ?? "write";
    update("assertions", [...assertions, { id: nextId(assertions, "assertion"), type: structured ? "structured" : assertionType, ...options[assertionType], evidence: [assertionType === "json_equal" ? responseEvidence : assertionType === "business_field" || structured ? "business" : "page"] }]);
  }
  return <div className="min-w-0 space-y-3">
    {error && <p role="alert" className="break-words text-sm text-red-600">{error}</p>}
    {base && <label className="block text-sm">能力来源站点<select aria-label="用例能力来源站点" className={control} value={targetId} onChange={e => setTargetId(e.target.value)}><option value="">选择已安装站点</option>{targets.map(t => <option key={t.id} value={t.id}>{envs.find(e => e.id === t.environment_id)?.name ?? t.configuration.adapter} · {t.configuration.build_id}</option>)}</select></label>}
    {target && <><label className="block text-sm">已配置角色账号<select aria-label="用例已配置账号" className={control} value={String(value.account_ref ?? "")} onChange={e => update("account_ref", e.target.value || null)}><option value="">角色默认账号</option>{!accounts.some(a => a.reference === value.account_ref) && !!value.account_ref && <option value={String(value.account_ref)}>当前引用：{String(value.account_ref)}（此站点未配置）</option>}{accounts.map(a => <option key={a.reference} value={a.reference}>{a.reference} · {a.role}</option>)}</select></label><fieldset className="space-y-2"><legend className="text-sm">已安装能力绑定</legend>{needs.map((need, index) => <label key={index} className="block text-sm">{String(need.kind)}<select aria-label={`用例安装能力 ${String(need.kind)}`} className={control} value={`${String(need.name)}@${String(need.version)}`} onChange={e => { const cap = target.capabilities.find(c => `${c.name}@${c.version}` === e.target.value); if (cap) update("capabilities", needs.map((n, i) => i === index ? { kind: cap.kind, name: cap.name, version: cap.version } : n)); }}><option value={`${String(need.name)}@${String(need.version)}`}>当前：{String(need.name)} · {String(need.version)}</option>{target.capabilities.filter(c => c.kind === need.kind && !(c.name === need.name && c.version === need.version)).map(c => <option key={`${c.name}@${c.version}`} value={`${c.name}@${c.version}`}>{target.configuration.adapter} · {c.kind} · v{c.version}</option>)}</select></label>)}</fieldset></>}
    <label className="block text-sm">账号引用<input className={control} aria-label="用例账号引用" value={String(value.account_ref ?? "")} onChange={e => update("account_ref", e.target.value || null)} /></label>
    <label className="block text-sm">初态准备方式<select className={control} value={String(value.preparation_mode ?? "manual_binding")} onChange={e => update("preparation_mode", e.target.value)}><option value="manual_binding">人工绑定</option><option value="template">已安装模板</option></select></label>
    {!!value.preparation && <Fields name="准备条件" value={value.preparation} change={next => update("preparation", next)} />}
    {!value.preparation && value.preparation_mode === "template" && <button type="button" className={button} disabled={!target?.capabilities.some(c => c.kind === "preparation")} onClick={() => { const cap = target?.capabilities.find(c => c.kind === "preparation"); if (cap) update("preparation", { name: cap.name, version: cap.version, parameters: { initial_state: "draft", target_action: "confirm", quantity: 2, stock: 20 } }); }}><Plus size={15} />新增准备条件</button>}
    <Fields name="测试数据" value={value.data} change={next => update("data", next)} />
    <details className="border-y border-[var(--line)] py-3"><summary className="cursor-pointer text-sm">精确动作</summary><div className="mt-3 space-y-4">{actions.map((action, index) => <fieldset className="space-y-2" key={index}><legend className="text-sm font-medium">{String(action.description ?? action.id)}</legend><label className="block text-sm">动作说明<input className={control} value={String(action.description ?? "")} onChange={e => update("actions", actions.map((a, n) => n === index ? { ...a, description: e.target.value } : a))} /></label><Fields name="批准输入" value={action.approved_input} change={next => update("actions", actions.map((a, n) => n === index ? { ...a, approved_input: next } : a))} /><Fields name="允许的对象" value={action.allowed_object_ids} change={next => update("actions", actions.map((a, n) => n === index ? { ...a, allowed_object_ids: next } : a))} /></fieldset>)}</div></details>
    <details className="border-y border-[var(--line)] py-3"><summary className="cursor-pointer text-sm">结果断言</summary><div className="mt-3 space-y-4">{assertions.map((assertion, index) => <fieldset className="space-y-2" key={index}><legend className="text-sm font-medium">{String(assertion.id)} · {String(assertion.type)}</legend><Fields name="断言条件" value={assertion.parameters} change={next => update("assertions", assertions.map((a, n) => n === index ? { ...a, parameters: next } : a))} /><Fields name="预期值" value={assertion.expected} change={next => update("assertions", assertions.map((a, n) => n === index ? { ...a, expected: next } : a))} /><Fields name="证据标签" value={assertion.evidence} change={next => update("assertions", assertions.map((a, n) => n === index ? { ...a, evidence: next } : a))} /></fieldset>)}</div></details>
    {!!value.page_collections && <Fields name="分页采集" value={value.page_collections} change={next => update("page_collections", next)} />}
    {!!value.bindings && <Fields name="运行时绑定" value={value.bindings} change={next => update("bindings", next)} />}
    <fieldset className="space-y-3 border-t border-[var(--line)] pt-3"><legend className="text-sm">新增执行声明</legend>
      <button type="button" className={button} onClick={() => update("actions", [...actions, { id: nextId(actions, "action"), description: "", channel: value.channel === "api" ? "api" : "ui", approved_input: { action: "http_request", method: "POST", path: "/api/orders", body: { namespace: "", customer_id: "", lines: [{ product_id: "", quantity: 1 }], request_key: "" } }, allowed_object_ids: [], evidence_required: ["write"], allowed_branches: ["success"] }])}><Plus size={15} />新增精确动作</button>
      <label className="block text-sm">新增断言类型<select aria-label="新增断言类型" className={control} value={assertionType} onChange={e => setAssertionType(e.target.value)}>{Object.entries({ business_field: "业务字段", page_text: "页面文字", element_exists: "元素存在", url: "页面地址", structured: "集合计数", authenticated_identity: "登录账号核验", unauthenticated_identity: "未登录身份核验", json_equal: "完整响应相等", unique: "集合唯一性", unchanged: "初态与结果不变", delta: "数值变化", contains: "集合包含", inventory_balanced: "库存守恒", list_complete: "分页完整性" }).map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select></label>
      <button type="button" className={button} onClick={addAssertion}><Plus size={15} />新增结果断言</button>
      <button type="button" className={button} onClick={() => { const rows = (value.bindings ?? []) as Value[]; update("bindings", [...rows, { name: nextId(rows, "binding", "name"), type: "object_id", source: "initial", path: ["id"] }]); }}><Plus size={15} />新增运行时绑定</button>
      <button type="button" className={button} disabled={target?.configuration.adapter !== "order.v3"} title="订单站点 order.v3 分页采集" onClick={() => { const rows = (value.page_collections ?? []) as Value[]; update("page_collections", [...rows, { id: nextId(rows, "collection"), state: "", number: "", customer: "", max_pages: 20 }]); }}><Plus size={15} />新增分页采集</button>
    </fieldset>
  </div>;
}
