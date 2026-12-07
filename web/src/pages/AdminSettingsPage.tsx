import { useEffect, useState } from "react";
import { BrowserQuotaStatus } from "../components/BrowserQuotaStatus";
import { CapacitySettings } from "../components/CapacitySettings";
import { SchedulerStatus } from "../components/SchedulerStatus";
import { AccountLeaseStatus } from "../components/AccountLeaseStatus";
import { ModelQuotaStatus } from "../components/ModelQuotaStatus";
import { DeliveryStatus } from "../components/DeliveryStatus";
import { RecoveryStatus } from "../components/RecoveryStatus";
import { CancellationStatus } from "../components/CancellationStatus";
import { ExecutionTelemetry } from "../components/ExecutionTelemetry";
import { useTranslation } from "react-i18next";
import { api, type FeishuStatus, type LlmStatus, type LlmProbeResult } from "../lib/api";
import { PlugZap, Loader2 } from "lucide-react";
import { LlmProbeResults } from "../components/LlmProbeResults";
import { useAuth } from "../lib/auth";
import { Button, Card, Checkbox, Field, Input } from "../components/ui";
import { useToast } from "../components/toast";

export function AdminSettingsPage() {
  const { t } = useTranslation();
  const toast = useToast();
  const { gitlabEnabled, feishuEnabled } = useAuth();
  const [tokenSet, setTokenSet] = useState(false);
  const [token, setToken] = useState("");
  const [saving, setSaving] = useState(false);

  // LLM model
  const [llm, setLlm] = useState<LlmStatus | null>(null);
  const [llmBaseUrl, setLlmBaseUrl] = useState("");
  const [llmModel, setLlmModel] = useState("");
  const [llmAgentModel, setLlmAgentModel] = useState("");
  const [llmApiKey, setLlmApiKey] = useState("");
  const [savingLlm, setSavingLlm] = useState(false);
  const [probeEnabled, setProbeEnabled] = useState(false);
  const [probing, setProbing] = useState(false);
  const [checkVision, setCheckVision] = useState(false);
  const [probeResult, setProbeResult] = useState<LlmProbeResult | null>(null);
  const [probeError, setProbeError] = useState("");
  const [requestPolicy, setRequestPolicy] = useState<{
    enabled: boolean; request_timeout_s: number; max_attempts: number;
  } | null>(null);

  useEffect(() => {
    setProbeResult(null);
    setProbeError("");
  }, [llmBaseUrl, llmModel, llmAgentModel, llmApiKey, checkVision]);

  // Feishu
  const [fs, setFs] = useState<FeishuStatus | null>(null);
  const [appId, setAppId] = useState("");
  const [apiBase, setApiBase] = useState("https://open.feishu.cn");
  const [autoAnswer, setAutoAnswer] = useState(true);
  const [appSecret, setAppSecret] = useState("");
  const [verifToken, setVerifToken] = useState("");
  const [savingFs, setSavingFs] = useState(false);

  const webhookUrl = `${window.location.origin}/api/feishu/events`;

  const load = () =>
    api
      .getAdminSettings()
      .then((s) => {
        setTokenSet(s.gitlab_token_set);
        setLlm(s.llm);
        setProbeEnabled(s.llm_probe_enabled === true);
        setRequestPolicy(s.llm_budget ?? null);
        setLlmBaseUrl(s.llm.base_url);
        setLlmModel(s.llm.model);
        setLlmAgentModel(s.llm.agent_model);
        setFs(s.feishu);
        setAppId(s.feishu.app_id);
        setApiBase(s.feishu.api_base);
        setAutoAnswer(s.feishu.auto_answer_detected);
      })
      .catch(() => {});
  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const saveLlm = async () => {
    setSavingLlm(true);
    try {
      const r = await api.setLlmSettings({
        base_url: llmBaseUrl.trim(),
        model: llmModel.trim(),
        agent_model: llmAgentModel.trim(),
        api_key: llmApiKey.trim() || undefined,
      });
      setLlm(r);
      setLlmBaseUrl(r.base_url);
      setLlmModel(r.model);
      setLlmAgentModel(r.agent_model);
      setLlmApiKey("");
      toast("success", t("Saved"));
    } catch (e) {
      toast("error", String(e));
    } finally {
      setSavingLlm(false);
    }
  };

  const probeLlm = async () => {
    setProbing(true);
    setProbeResult(null);
    setProbeError("");
    try {
      setProbeResult(await api.probeLlmSettings({
        base_url: llmBaseUrl.trim(), model: llmModel.trim(),
        agent_model: llmAgentModel.trim(), api_key: llmApiKey.trim() || undefined,
        check_vision: checkVision, timeout_s: 15,
      }));
    } catch (e) {
      const message = e instanceof Error ? e.message : "";
      const known = ["Invalid endpoint URL", "Enter a key for the changed endpoint", "Enter a model"];
      setProbeError(known.find(s => message.includes(s)) || "Detection unavailable. Check the service and try again.");
    } finally {
      setProbing(false);
    }
  };

  const save = async () => {
    setSaving(true);
    try {
      const r = await api.setGitlabToken(token.trim());
      setTokenSet(r.gitlab_token_set);
      setToken("");
      toast("success", t("Saved"));
    } catch (e) {
      toast("error", String(e));
    } finally {
      setSaving(false);
    }
  };

  const saveFeishu = async () => {
    setSavingFs(true);
    try {
      const r = await api.setFeishuSettings({
        app_id: appId.trim(),
        api_base: apiBase.trim(),
        auto_answer_detected: autoAnswer,
        app_secret: appSecret.trim() || undefined,
        verification_token: verifToken.trim() || undefined,
      });
      setFs(r);
      setAppSecret("");
      setVerifToken("");
      toast("success", t("Saved"));
    } catch (e) {
      toast("error", String(e));
    } finally {
      setSavingFs(false);
    }
  };

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-semibold text-ink-900">{t("System settings")}</h1>
        <p className="mt-1 text-sm text-ink-500">{t("Server-wide configuration (admin only).")}</p>
      </div>

      <CapacitySettings />
      <BrowserQuotaStatus />
      <SchedulerStatus />
      <AccountLeaseStatus />
      <ModelQuotaStatus />
      <DeliveryStatus />
      <RecoveryStatus />
      <CancellationStatus />
      <ExecutionTelemetry />
      <Card className="max-w-2xl space-y-3 p-4">
        <div>
          <div className="text-sm font-medium text-ink-900">{t("LLM model")}</div>
          <div className="text-xs text-ink-500">
            {t("The OpenAI-compatible endpoint and models behind the browser agent and the judge. Changes apply to new runs — no redeploy.")}
          </div>
        </div>
        <Field label={t("Base URL (OpenAI-compatible)")}>
          <Input disabled={probing} value={llmBaseUrl} onChange={(e) => setLlmBaseUrl(e.target.value)}
            placeholder="https://api.openai.com/v1" />
        </Field>
        <Field label={llm?.api_key_set ? t("API key (set — leave blank to keep)") : t("API key")}>
          <Input disabled={probing} type="password" value={llmApiKey} onChange={(e) => setLlmApiKey(e.target.value)}
            placeholder={llm?.api_key_set ? "••••••••" : "sk-…"} />
        </Field>
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <Field label={t("Model (judge + default)")}>
            <Input disabled={probing} value={llmModel} onChange={(e) => setLlmModel(e.target.value)} placeholder="gpt-4o" />
          </Field>
          <Field label={t("Agent model (optional — empty uses Model)")}>
            <Input disabled={probing} value={llmAgentModel} onChange={(e) => setLlmAgentModel(e.target.value)}
              placeholder={t("e.g. a local VLM")} />
          </Field>
        </div>
        {probeEnabled && <label className="flex items-center gap-2 text-sm text-ink-700">
          <Checkbox checked={checkVision} disabled={probing} onChange={e => setCheckVision(e.target.checked)} />
          {t("Include image input detection")}
        </label>}
        <div className="flex flex-wrap items-center gap-3">
          <Button onClick={saveLlm} disabled={savingLlm || probing}>{savingLlm ? t("Saving…") : t("Save")}</Button>
          {probeEnabled && <Button variant="outline" onClick={probeLlm} disabled={probing || savingLlm || !llmBaseUrl.trim() || !llmModel.trim()}>
            {probing ? <Loader2 className="h-4 w-4 animate-spin" /> : <PlugZap className="h-4 w-4" />}
            {t(probing ? "Detecting…" : "Detect connection")}
          </Button>}
          <span className="text-xs text-ink-500">
            {llm?.api_key_set ? t("API key is set.") : t("No API key set — the gateway may reject calls.")}
          </span>
        </div>
        <p className="text-xs text-ink-500">
          {t("The judge model needs vision (screenshots are evidence). Values here override .env; key stored encrypted.")}
        </p>
        {requestPolicy && <div className="flex flex-wrap items-center gap-x-4 gap-y-1 border-t border-[var(--line)] pt-3 text-xs text-ink-500" aria-label={t("Model request policy")}>
          <span className="font-medium text-ink-700">{t("Model request policy")}</span>
          <span>{t(requestPolicy.enabled ? "Budget enabled" : "Legacy policy")}</span>
          {requestPolicy.enabled && <>
            <span>{t("Per request: {{seconds}} s", { seconds: requestPolicy.request_timeout_s })}</span>
            <span>{t("Maximum {{count}} attempts (including first)", { count: requestPolicy.max_attempts })}</span>
          </>}
        </div>}
        {probeError && <p role="alert" className="break-words text-sm text-[var(--bad-fg)]">{t(probeError)}</p>}
        {probeResult && <LlmProbeResults result={probeResult} />}
      </Card>

      {gitlabEnabled && (
      <Card className="max-w-2xl space-y-3 p-4">
        <div>
          <div className="text-sm font-medium text-ink-900">{t("Global GitLab token")}</div>
          <div className="text-xs text-ink-500">
            {t("An api-scope token used for GitLab sync across all projects. Projects then only pick a GitLab project.")}
          </div>
        </div>
        <Field label={tokenSet ? t("Access token (set — leave blank to keep)") : t("Access token (api scope)")}>
          <Input type="password" value={token} onChange={(e) => setToken(e.target.value)}
            placeholder={tokenSet ? "••••••••" : "glpat-…"} />
        </Field>
        <div className="flex items-center gap-3">
          <Button onClick={save} disabled={saving}>{saving ? t("Saving…") : t("Save")}</Button>
          <span className="text-xs text-ink-500">
            {tokenSet ? t("A global token is set.") : t("No global token set.")}
          </span>
          {tokenSet && (
            <button className="text-xs text-[var(--bad-fg)] hover:underline"
              onClick={() => api.setGitlabToken("").then(() => setTokenSet(false)).catch((e) => toast("error", String(e)))}>
              {t("Clear")}
            </button>
          )}
        </div>
        <p className="text-xs text-ink-500">{t("Stored encrypted; never returned. Enter it here — not in code.")}</p>
      </Card>
      )}

      {feishuEnabled && (
      <Card className="max-w-2xl space-y-3 p-4">
        <div>
          <div className="text-sm font-medium text-ink-900">{t("Feishu bot")}</div>
          <div className="text-xs text-ink-500">
            {t("Collect problems from a Feishu chat into Feedback / Issues. Configure the self-built app here.")}
          </div>
        </div>

        <div className="rounded-lg bg-[var(--panel2)] px-3 py-2 text-xs text-ink-700">
          <div>{t("Long-connection mode needs no callback URL — just the app credentials below.")}</div>
          <div className="mt-1 text-ink-500">
            {t("(Webhook mode only) Event subscription URL:")}{" "}
            <code className="break-all font-mono text-brand-700">{webhookUrl}</code>
          </div>
        </div>

        <Field label={t("App ID")}>
          <Input value={appId} onChange={(e) => setAppId(e.target.value)} placeholder="cli_xxx" />
        </Field>
        <Field label={fs?.app_secret_set ? t("App Secret (set — leave blank to keep)") : t("App Secret")}>
          <Input type="password" value={appSecret} onChange={(e) => setAppSecret(e.target.value)}
            placeholder={fs?.app_secret_set ? "••••••••" : ""} />
        </Field>
        <Field label={fs?.verification_token_set ? t("Verification Token (set — leave blank to keep)") : t("Verification Token")}>
          <Input type="password" value={verifToken} onChange={(e) => setVerifToken(e.target.value)}
            placeholder={fs?.verification_token_set ? "••••••••" : ""} />
        </Field>
        <Field label={t("API base")}>
          <Input value={apiBase} onChange={(e) => setApiBase(e.target.value)}
            placeholder="https://open.feishu.cn" />
        </Field>
        <label className="flex items-center gap-2 text-sm text-ink-700">
          <Checkbox checked={autoAnswer} onChange={(e) => setAutoAnswer(e.target.checked)} />
          {t("Auto-answer context-detected questions (not just @-mentions)")}
        </label>

        <div className="flex items-center gap-3">
          <Button onClick={saveFeishu} disabled={savingFs}>{savingFs ? t("Saving…") : t("Save")}</Button>
          <span className="text-xs text-ink-500">
            {fs?.app_secret_set ? t("Bot credentials are set.") : t("Bot not configured yet.")}
          </span>
        </div>
        <p className="text-xs text-ink-500">
          {t("Secrets stored encrypted; never returned. Leave the Encrypt Key blank in the Feishu console.")}
        </p>
      </Card>
      )}
    </div>
  );
}
