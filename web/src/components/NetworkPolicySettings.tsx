import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { RotateCcw, Save, ShieldCheck } from "lucide-react";
import { api, type BrowserNetworkPolicy } from "../lib/api";
import { Badge, Button, Field, Textarea } from "./ui";
import { useToast } from "./toast";

export function NetworkPolicySettings({ pid }: { pid: number }) {
  const { t } = useTranslation();
  const toast = useToast();
  const [policy, setPolicy] = useState<BrowserNetworkPolicy | null>(null);
  const [origins, setOrigins] = useState("");
  const [networks, setNetworks] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  const apply = (value: BrowserNetworkPolicy) => {
    setPolicy(value);
    setOrigins(value.allowed_origins.join("\n"));
    setNetworks(value.allowed_private_networks.join("\n"));
  };
  useEffect(() => {
    let alive = true;
    setPolicy(null);
    setError("");
    api.getNetworkPolicy(pid).then((value) => { if (alive) apply(value); })
      .catch((e) => { if (alive) setError(String(e)); });
    return () => { alive = false; };
  }, [pid]);

  const save = async () => {
    setBusy(true);
    setError("");
    const lines = (value: string) => value.split("\n").map((line) => line.trim()).filter(Boolean);
    try {
      apply(await api.setNetworkPolicy(pid, {
        allowed_origins: lines(origins), allowed_private_networks: lines(networks),
      }));
      toast("success", t("Settings saved"));
    } catch (e) {
      setError(String(e));
    } finally {
      setBusy(false);
    }
  };

  return <section className="min-w-0 space-y-4 border-y border-[var(--line)] py-5" aria-label={t("Browser access policy")}>
    <div className="flex flex-wrap items-center gap-2">
      <ShieldCheck className="h-4 w-4" aria-hidden="true" />
      <h2 className="text-sm font-medium">{t("Browser access policy")}</h2>
      {policy && <Badge>{t(policy.mode === "enforce" ? "Enforced" : "Development bypass")}</Badge>}
      {policy && <span className="text-xs text-ink-500">{t("New executions")}</span>}
    </div>
    {error && <p role="alert" className="break-words text-sm text-[var(--bad-fg)]">{error}</p>}
    {!policy && !error && <div className="text-sm text-ink-500">{t("Loading…")}</div>}
    {policy && <>
      <Field label={t("Configured base targets")}>
        <div className="space-y-1 break-all font-mono text-xs text-ink-700">
          {policy.base_targets.length ? policy.base_targets.map((url) => <div key={url}>{url}</div>) : "—"}
        </div>
      </Field>
      <div className="grid min-w-0 gap-4 sm:grid-cols-2">
        <Field label={t("Additional allowed origins")}>
          <Textarea aria-label={t("Additional allowed origins")} rows={4} value={origins}
            disabled={busy || !policy.can_edit} onChange={(e) => setOrigins(e.target.value)}
            placeholder={"https://cdn.example.com\nhttps://login.example.com"} className="w-full min-w-0 font-mono text-xs" />
        </Field>
        <Field label={t("Allowed private networks")}>
          <Textarea aria-label={t("Allowed private networks")} rows={4} value={networks}
            disabled={busy || !policy.can_edit} onChange={(e) => setNetworks(e.target.value)}
            placeholder={"127.0.0.1/32\n10.20.0.0/16"} className="w-full min-w-0 font-mono text-xs" />
        </Field>
      </div>
      {policy.can_edit && <div className="flex items-center gap-2">
        <Button onClick={save} disabled={busy}><Save size={15} />{t("Save changes")}</Button>
        <Button variant="ghost" disabled={busy} title={t("Reset changes")} aria-label={t("Reset changes")}
          onClick={() => { apply(policy); setError(""); }}><RotateCcw size={15} /></Button>
      </div>}
    </>}
  </section>;
}
