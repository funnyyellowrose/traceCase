import { useEffect, useState } from "react";
import { Ban, Camera, Play, Plus, RefreshCw } from "lucide-react";
import { deliveryPost as post, deliveryRequest as request, type AssetVersion, type Workflow } from "../lib/delivery";

const control = "w-full min-w-0 rounded border border-[var(--line)] bg-[var(--panel)] px-3 py-2 text-sm";
const button = "inline-flex min-h-9 items-center justify-center gap-2 rounded border border-[var(--line)] px-3 py-2 text-sm disabled:opacity-40";
type Environment = { id: number; name: string; base_url: string };
type InstalledTarget = { id: string; environment_id: number; configuration: { adapter: string; build_id: string } };
type Grant = { id: string; revoked: boolean; payload: { read_urls: string[]; environment_id: number; target_role: string; login: unknown; expires_at: string } };
type Capture = { id: string; attempt: number; payload: { title: string; url: string; text: string; controls: unknown[]; blocked_requests: unknown[] } };

export function SurveyPanel({ base, assets, editable }: { base: string; assets: AssetVersion[]; editable: boolean }) {
  const [envs, setEnvs] = useState<Environment[]>([]);
  const [roles, setRoles] = useState<string[]>([]);
  const [targets, setTargets] = useState<InstalledTarget[]>([]);
  const [target, setTarget] = useState(""), [namespace, setNamespace] = useState("demo"), [createForm, setCreateForm] = useState(false);
  const [grants, setGrants] = useState<Grant[]>([]);
  const [flows, setFlows] = useState<Workflow[]>([]);
  const [captures, setCaptures] = useState<Record<string, Capture[]>>({});
  const [busy, setBusy] = useState(false), [error, setError] = useState("");
  const [envName, setEnvName] = useState(""), [envUrl, setEnvUrl] = useState(""), [newRoles, setNewRoles] = useState("");
  const [env, setEnv] = useState(""), [role, setRole] = useState(""), [urls, setUrls] = useState("");
  const [identitySelector, setIdentitySelector] = useState(""), [identityText, setIdentityText] = useState("");
  const [allowLogin, setAllowLogin] = useState(false), [attested, setAttested] = useState(false);
  const [loginUrl, setLoginUrl] = useState(""), [submitUrl, setSubmitUrl] = useState("");
  const [username, setUsername] = useState(""), [password, setPassword] = useState("");
  const [userSelector, setUserSelector] = useState('input[name="username"]'), [passSelector, setPassSelector] = useState('input[name="password"]'), [submitSelector, setSubmitSelector] = useState('button[type="submit"]');
  const [minutes, setMinutes] = useState(30), [reason, setReason] = useState(""), [sources, setSources] = useState<string[]>([]);
  async function refresh() {
    const [e, g, f] = await Promise.all([request<{ items: Environment[]; roles: string[] }>(`${base}/environments`), request<{ items: Grant[] }>(`${base}/survey-grants`), request<{ items: Workflow[] }>(`${base}/workflows`)]);
    setEnvs(e.items); setRoles(e.roles); setGrants(g.items); setFlows(f.items);
    setTargets((await request<{ items: InstalledTarget[] }>(`${base}/execution-targets`)).items);
    if (!env && e.items.length) setEnv(String(e.items[0].id));
    if (!role && e.roles.length) setRole(e.roles[0]);
    const stages = f.items.flatMap(v => v.stages).filter(s => s.mode === "survey");
    const evidence = await Promise.all(stages.map(async s => [s.id, (await request<{ items: Capture[] }>(`${base}/stages/${s.id}/captures`)).items] as const));
    setCaptures(Object.fromEntries(evidence));
  }
  async function mutate(fn: () => Promise<unknown>) { setBusy(true); setError(""); try { await fn(); await refresh(); } catch (e) { setError((e as Error).message); } finally { setBusy(false); } }
  useEffect(() => { void refresh().catch(e => setError(e.message)); const timer = setInterval(() => void refresh().catch(() => {}), 3500); return () => clearInterval(timer); }, [base]);
  const field = (label: string, value: string, update: (v: string) => void, type = "text") => <label className="block space-y-1 text-sm"><span>{label}</span><input aria-label={label} type={type} required className={control} value={value} onChange={e => update(e.target.value)} autoComplete={type === "password" ? "new-password" : "off"} /></label>;
  return <div className="min-w-0 space-y-5">
    {error && <p role="alert" className="break-words text-sm text-red-600">{error}</p>}
    {editable && <details className="border-y border-[var(--line)] py-3"><summary className="cursor-pointer text-sm">已安装站点页面勘察</summary><form className="mt-4 space-y-3" onSubmit={e => { e.preventDefault(); void mutate(() => post(`${base}/target-survey-grants`, { target_id: target, target_role: role, namespace, views: createForm ? ["orders", "create_form"] : ["orders"], safe_get_attested: attested, login_authorized: allowLogin, expires_at: new Date(Date.now() + minutes * 60000).toISOString(), reason })); }}>
      <label className="block text-sm">目标站点<select aria-label="页面勘察目标站点" required className={control} value={target} onChange={e => setTarget(e.target.value)}><option value="">选择站点</option>{targets.filter(t => t.configuration.adapter === "order.v3").map(t => <option key={t.id} value={t.id}>{envs.find(e => e.id === t.environment_id)?.name ?? "订单站点"} · {t.configuration.build_id}</option>)}</select></label>
      <label className="block text-sm">站点身份<select aria-label="页面勘察站点身份" required className={control} value={role} onChange={e => setRole(e.target.value)}><option value="">选择身份</option>{roles.map(r => <option key={r}>{r}</option>)}</select></label>
      {field("数据命名空间", namespace, setNamespace)}
      <label className="flex gap-2 text-sm"><input type="checkbox" checked={createForm} onChange={e => setCreateForm(e.target.checked)} />包含新建订单表单</label>
      <label className="flex gap-2 text-sm"><input type="checkbox" required checked={attested} onChange={e => setAttested(e.target.checked)} />确认读取页面无业务写入副作用</label>
      <label className="flex gap-2 text-sm"><input type="checkbox" required checked={allowLogin} onChange={e => setAllowLogin(e.target.checked)} />授权使用该身份已配置账号登录</label>
      {field("本次勘察原因", reason, setReason)}<button className={button} disabled={busy}><Plus size={15} />保存站点勘察授权</button>
    </form></details>}
    <div className="flex items-center justify-between"><h2 className="text-base font-semibold">受限网页勘察</h2><button title="刷新勘察" aria-label="刷新勘察" className={button} onClick={() => void mutate(refresh)}><RefreshCw size={16} /></button></div>
    {editable && <details className="border-y border-[var(--line)] py-3"><summary className="cursor-pointer text-sm">新增目标环境</summary><form className="mt-4 space-y-3" onSubmit={e => { e.preventDefault(); void mutate(async () => { const saved = await post<Environment>(`${base}/environments`, { name: envName, base_url: envUrl, roles: newRoles.split(",").map(s => s.trim()).filter(Boolean) }); setEnv(String(saved.id)); }); }}>
      {field("环境名称", envName, setEnvName)}{field("目标网址", envUrl, setEnvUrl, "url")}{field("站点角色（逗号分隔）", newRoles, setNewRoles)}<button className={button} disabled={busy}><Plus size={15} />保存环境</button>
    </form></details>}
    {editable && <form className="space-y-4 border-b border-[var(--line)] pb-5" onSubmit={e => { e.preventDefault(); void mutate(async () => { await post(`${base}/survey-grants`, { environment_id: Number(env), target_role: role, read_urls: urls.split("\n").map(s => s.trim()).filter(Boolean), safe_get_attested: attested, identity_selector: identitySelector, identity_text: identityText, expires_at: new Date(Date.now() + minutes * 60000).toISOString(), reason, login: allowLogin ? { page_url: loginUrl, submit_url: submitUrl, username_selector: userSelector, password_selector: passSelector, submit_selector: submitSelector, username, password } : null }); setPassword(""); }); }}>
      <div className="grid gap-3 sm:grid-cols-2"><label className="text-sm">目标环境<select aria-label="勘察环境" required className={control} value={env} onChange={e => setEnv(e.target.value)}><option value="">选择环境</option>{envs.map(e => <option key={e.id} value={e.id}>{e.name}</option>)}</select></label><label className="text-sm">目标身份<select aria-label="勘察角色" required className={control} value={role} onChange={e => setRole(e.target.value)}><option value="">选择角色</option>{roles.map(r => <option key={r}>{r}</option>)}</select></label></div>
      <label className="block space-y-1 text-sm">允许读取的完整 URL（每行一项）<textarea aria-label="授权读取网址" rows={3} required className={control} value={urls} onChange={e => setUrls(e.target.value)} /></label>
      <label className="flex items-start gap-2 text-sm"><input type="checkbox" required checked={attested} onChange={e => setAttested(e.target.checked)} />已确认这些 GET 页面无业务写入副作用</label>
      <div className="grid gap-3 sm:grid-cols-2">{field("身份校验选择器", identitySelector, setIdentitySelector)}{field("预期身份文本", identityText, setIdentityText)}</div>
      <label className="flex items-center gap-2 text-sm"><input type="checkbox" checked={allowLogin} onChange={e => setAllowLogin(e.target.checked)} />单独授权账号密码登录</label>
      {allowLogin && <div className="grid gap-3 sm:grid-cols-2">{field("登录页面 URL", loginUrl, setLoginUrl, "url")}{field("登录提交 URL", submitUrl, setSubmitUrl, "url")}{field("登录账号", username, setUsername)}{field("登录密码", password, setPassword, "password")}{field("账号选择器", userSelector, setUserSelector)}{field("密码选择器", passSelector, setPassSelector)}{field("登录按钮选择器", submitSelector, setSubmitSelector)}</div>}
      <div className="grid gap-3 sm:grid-cols-[10rem_1fr]"><label className="text-sm">授权有效期（分钟）<input aria-label="勘察授权有效期" className={control} type="number" min={1} max={1440} required value={minutes} onChange={e => setMinutes(Number(e.target.value))} /></label>{field("授权原因", reason, setReason)}</div>
      <button className={button} disabled={busy}><Plus size={15} />保存勘察授权</button>
    </form>}
    <fieldset className="space-y-2"><legend className="mb-2 text-sm">关联需求资料</legend>{assets.filter(a => a.kind === "source").map(a => <label key={a.version_id} className="flex gap-2 text-sm"><input type="checkbox" checked={sources.includes(a.version_id)} onChange={e => setSources(e.target.checked ? [...sources, a.version_id] : sources.filter(id => id !== a.version_id))} /><span className="min-w-0 break-words">{a.title} · v{a.number}</span></label>)}</fieldset>
    <div className="divide-y divide-[var(--line)]">{grants.map(g => <article key={g.id} className="space-y-2 py-4 text-sm"><p className="break-words font-medium">{g.payload.target_role} · {g.revoked ? "已撤销" : `有效期至 ${new Date(g.payload.expires_at).toLocaleString()}`}</p>{g.payload.read_urls.map(url => <p className="break-all text-ink-500" key={url}>{url}</p>)}{editable && !g.revoked && <div className="flex flex-wrap gap-2"><button className={button} disabled={busy || !sources.length || Date.parse(g.payload.expires_at) <= Date.now()} onClick={() => void mutate(async () => { const limits = { max_calls: 1, max_tokens: 1000, max_steps: 20, deadline: g.payload.expires_at }; const flow = await post<Workflow>(`${base}/workflows`, { name: `网页勘察 · ${g.payload.target_role}`, input_versions: sources, limits }, true); const stage = await post<{ id: string }>(`${base}/workflows/${flow.id}/stages`, { role: "operation", mode: "survey", input_versions: sources, environment_id: g.payload.environment_id, target_role: g.payload.target_role, survey_grant_id: g.id, limits, authentication: { initial_state: "unauthenticated", allow_session_reuse: false, allow_login: !!g.payload.login, allow_refresh: false, expected_transition: "none", identity_check: "explicit survey grant identity selector" } }, true); await post(`${base}/stages/${stage.id}/dispatch`, {}); })}><Play size={15} />开始勘察</button><button className={button} disabled={busy} onClick={() => void mutate(() => post(`${base}/survey-grants/${g.id}/revoke`, {}))}><Ban size={15} />撤销授权</button></div>}</article>)}</div>
    <section className="space-y-3 border-t border-[var(--line)] pt-4"><h2 className="text-base font-semibold">勘察记录</h2>{flows.flatMap(f => f.stages).filter(s => s.mode === "survey").map(s => <article className="space-y-3 border-b border-[var(--line)] py-3 text-sm" key={s.id}><p className="break-all">{s.id.slice(0, 8)} · {s.state} {s.reason ?? ""}</p>{s.state === "queued" && editable && <button className={button} onClick={() => void mutate(() => post(`${base}/stages/${s.id}/dispatch`, {}))}><Play size={15} />派发勘察</button>}{(captures[s.id] ?? []).map(c => <div className="space-y-2" key={c.id}><h3 className="break-words font-medium">{c.payload.title} · 页面观察</h3><p className="break-all text-ink-500">{c.payload.url}</p><pre className="max-h-64 overflow-y-auto whitespace-pre-wrap break-words">{c.payload.text}</pre><a className={button} href={`${base}/survey-captures/${c.id}/screenshot`} target="_blank" rel="noreferrer"><Camera size={15} />查看截图</a><details><summary>控件与拦截请求</summary><pre className="overflow-x-auto whitespace-pre-wrap break-all">{JSON.stringify({ controls: c.payload.controls, blocked_requests: c.payload.blocked_requests }, null, 2)}</pre></details></div>)}</article>)}</section>
  </div>;
}
