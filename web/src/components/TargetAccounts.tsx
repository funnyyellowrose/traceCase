import { useEffect, useState } from "react";
import { Save, Trash2 } from "lucide-react";
import { deliveryPost as post, deliveryRequest as request } from "../lib/delivery";

const control = "w-full min-w-0 rounded border border-[var(--line)] bg-[var(--panel)] px-3 py-2 text-sm";
const button = "inline-flex h-9 items-center gap-2 rounded border border-[var(--line)] px-3 text-sm disabled:opacity-40";
type Account = { reference: string; username: string; role: string };
type Accounts = { revision: number; roles: string[]; items: Account[] };
type Target = { id: string; enabled: boolean; environment_id: number; configuration: { adapter: string } };

export function TargetAccounts({ base }: { base: string }) {
  const [targets, setTargets] = useState<Target[]>([]), [allowed, setAllowed] = useState(false), [target, setTarget] = useState("");
  const [data, setData] = useState<Accounts | null>(null), [reference, setReference] = useState(""), [role, setRole] = useState(""), [username, setUsername] = useState(""), [password, setPassword] = useState(""), [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false), [error, setError] = useState("");
  useEffect(() => { void request<{ items: Target[]; can_manage_accounts: boolean }>(`${base}/execution-targets`).then(v => { setTargets(v.items.filter(t => t.enabled)); setAllowed(v.can_manage_accounts); }).catch(e => setError(e.message)); }, [base]);
  useEffect(() => { setData(null); setPassword(""); setReference(""); setUsername(""); setRole(""); if (target) void request<Accounts>(`${base}/execution-targets/${target}/accounts`).then(setData).catch(e => setError(e.message)); }, [base, target]);
  async function save(remove: boolean) {
    if (!data) return;
    setBusy(true); setError("");
    try { const next = await post<Accounts>(`${base}/execution-targets/${target}/accounts`, { expected_revision: data.revision, reference, reason, remove, ...(remove ? {} : { role, username, password: password || null }) }); setData(next); setPassword(""); setReason(""); if (remove) { setReference(""); setUsername(""); setRole(""); } } catch (e) { setError((e as Error).message); } finally { setBusy(false); }
  }
  if (!allowed) return null;
  return <details className="border-y border-[var(--line)] py-3"><summary className="cursor-pointer text-sm">站点账号引用</summary><div className="mt-3 space-y-3">
    {error && <p role="alert" className="break-words text-sm text-red-600">{error}</p>}
    <label className="block text-sm">目标站点<select aria-label="账号维护目标" className={control} value={target} onChange={e => setTarget(e.target.value)}><option value="">选择站点</option>{targets.map(t => <option value={t.id} key={t.id}>{t.configuration.adapter} · 环境 {t.environment_id}</option>)}</select></label>
    {data && <form className="space-y-3" onSubmit={e => { e.preventDefault(); void save(false); }}>
      <label className="block text-sm">已有账号<select aria-label="已有站点账号" className={control} value={data.items.some(a => a.reference === reference) ? reference : ""} onChange={e => { const account = data.items.find(a => a.reference === e.target.value); setReference(account?.reference ?? ""); setUsername(account?.username ?? ""); setRole(account?.role ?? ""); setPassword(""); }}><option value="">新增账号引用</option>{data.items.map(a => <option key={a.reference} value={a.reference}>{a.username} · {a.role} · {a.reference}</option>)}</select></label>
      <div className="grid gap-3 sm:grid-cols-2"><label className="text-sm">引用名称<input aria-label="站点账号引用名称" required className={control} maxLength={100} value={reference} onChange={e => setReference(e.target.value)} /></label><label className="text-sm">角色<select aria-label="站点账号维护角色" required className={control} value={role} onChange={e => setRole(e.target.value)}><option value="">选择角色</option>{data.roles.map(r => <option key={r}>{r}</option>)}</select></label><label className="text-sm">登录账号<input aria-label="站点账号登录名" required className={control} maxLength={200} value={username} onChange={e => setUsername(e.target.value)} /></label><label className="text-sm">新密码<input aria-label="站点账号新密码" type="password" autoComplete="new-password" className={control} maxLength={200} value={password} onChange={e => setPassword(e.target.value)} /></label></div>
      <label className="block text-sm">变更原因<textarea aria-label="站点账号变更原因" required className={control} value={reason} onChange={e => setReason(e.target.value)} /></label>
      <div className="flex flex-wrap gap-2"><button className={button} disabled={busy}><Save size={15} />保存账号引用</button><button type="button" className={button} disabled={busy || !reason.trim() || !data.items.some(a => a.reference === reference)} onClick={() => void save(true)}><Trash2 size={15} />移除引用</button></div>
    </form>}
  </div></details>;
}
