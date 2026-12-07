import { useTranslation } from "react-i18next";
import { CheckCircle2, CircleMinus, XCircle } from "lucide-react";
import type { LlmProbeResult } from "../lib/api";

const messages: Record<string, string> = {
  ok: "Sample validated",
  authentication: "Authentication or access denied",
  rate_limited: "Rate limited",
  provider_error: "Provider service error",
  model_unavailable: "Model unavailable",
  endpoint_unavailable: "Endpoint unavailable",
  incompatible_request: "Request format rejected",
  http_error: "HTTP request failed",
  invalid_response: "Response does not match the requested format",
  observation_mismatch: "Image observation could not be verified",
  timeout: "Detection timed out",
  network_error: "Network or TLS connection failed",
  text_failed: "Skipped because basic call failed",
  not_requested: "Not tested",
};

export function LlmProbeResults({ result }: { result: LlmProbeResult }) {
  const { t } = useTranslation();
  return (
    <section aria-label={t("Detection results")} aria-live="polite" className="space-y-3 border-t border-[var(--line)] pt-3">
      <div className="flex flex-wrap items-center justify-between gap-2 text-sm">
        <strong>{t(result.text_ready ? "Text checks passed" : "Text checks did not pass")}</strong>
        <span className="text-xs text-ink-500">{result.elapsed_ms} ms</span>
      </div>
      {result.models.map((model) => (
        <div key={model.model} className="min-w-0">
          <div className="mb-2 break-words text-sm font-medium">
            {model.model} <span className="font-normal text-ink-500">({model.roles.map(r => t(r === "agent" ? "Agent" : "Judge")).join(" / ")})</span>
          </div>
          <ul className="divide-y divide-[var(--line)]">
            {model.checks.map((check) => {
              const Icon = check.status === "passed" ? CheckCircle2 : check.status === "failed" ? XCircle : CircleMinus;
              return (
                <li key={`${check.kind}-${check.mode}`} className="flex flex-wrap items-start gap-2 py-2 text-xs">
                  <Icon aria-label={t(check.status)} className={`mt-0.5 h-4 w-4 shrink-0 ${check.status === "failed" ? "text-[var(--bad-fg)]" : check.status === "passed" ? "text-brand-600" : "text-ink-500"}`} />
                  <div className="min-w-0 flex-1 break-words">
                    <span className="font-medium">{t(check.kind === "text" ? "Basic call" : check.kind === "vision" ? "Image input" : "Structured output")}</span>
                    {check.kind === "structured" && <span className="ml-2 text-ink-500">{check.mode}</span>}
                    <div className="mt-0.5 text-ink-500">{t(messages[check.code] || "HTTP request failed")}{check.http_status && check.status === "failed" ? ` · HTTP ${check.http_status}` : ""}</div>
                  </div>
                  <span className="shrink-0 text-ink-500">{check.elapsed_ms} ms</span>
                </li>
              );
            })}
          </ul>
        </div>
      ))}
    </section>
  );
}
