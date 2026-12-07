import { useCallback, useEffect, useState } from "react";
import { Download, RefreshCw } from "lucide-react";
import { Button } from "./ui";

type Span = { id: string; parent_id: string | null; name: string; state: string; duration_ms: number | null;
  offset_ms: number; attempt_number: number | null; attempt_id: number | null;
  phase?: string; http_status?: number; input_tokens?: number; output_tokens?: number;
  endpoint_id?: string; model_id?: string; provider_request_id_hash?: string; error_type?: string };
type Trace = { id: string; case_id: number; worker_id: string; state: string; duration_ms: number | null;
  queue_ms: number | null; spans: Span[]; model_requests: number; known_input_tokens: number;
  known_output_tokens: number; usage_unknown_requests: number; cost_unknown_requests: number;
  known_costs: Record<string, string>; dropped_spans: number; degraded: boolean; observation_incomplete: boolean };
type Report = { enabled: boolean; coverage: string; truncated: boolean; cancel_latency_ms: number | null;
  recovery_gap_ms: number | null; traces: Trace[] };
type Overview = { enabled: boolean; sample_count: number; sample_limit: number; model_requests: number;
  usage_unknown_requests: number; known_input_tokens: number; known_output_tokens: number;
  degraded_traces: number; open_observations: number; worker_heartbeat_age_max_s: number | null;
  pools: Record<string, { enabled: boolean; used: number | null; quarantined: number | null }>;
  sources: Record<string, boolean>; scheduler: Record<string, number>; delivery: Record<string, number>;
  recovery: Record<string, number>; cancellation: Record<string, number>; error_categories: Record<string, number>;
  phase_stats: Record<string, { count: number; total_ms: number; p95_ms: number }> };
const names: Record<string, string> = { attempt: "用例尝试", browser_agent: "浏览器 Agent", judge: "裁判",
  model_http: "模型 HTTP", account_wait: "账号准入", browser_wait: "浏览器准入", model_wait: "模型准入",
  run_slot_wait: "运行槽位准入", legacy_lease_wait: "基础租约准入", session_capture: "登录态捕获",
  session_restore: "登录态恢复", artifact_upload: "产物保存" };
const states: Record<string, string> = { passed: "通过", failed: "未通过", error: "异常", cancelled: "已取消",
  interrupted: "中断", running: "进行中", completed: "结束", ok: "完成", http_error: "HTTP 异常" };
const duration = (ms: number | null | undefined) => ms == null ? "未知" : ms < 1000 ? `${Math.round(ms)} ms` : `${(ms / 1000).toFixed(2)} s`;
const source = (enabled: boolean, value: number | null | undefined) => enabled ? value ?? "未知" : "未启用";

function Facts({ values }: { values: [string, string | number][] }) {
  return <dl className="grid grid-cols-2 gap-x-4 gap-y-3 md:grid-cols-4">
    {values.map(([label, value]) => <div key={label} className="min-w-0">
      <dt className="text-xs text-ink-500">{label}</dt><dd className="mt-1 break-words font-medium">{value}</dd>
    </div>)}
  </dl>;
}

export function ExecutionTelemetry({ runId }: { runId?: number }) {
  const [report, setReport] = useState<Report | null>(null);
  const [overview, setOverview] = useState<Overview | null>(null);
  const [selected, setSelected] = useState("");
  const [error, setError] = useState(false);
  const [exporting, setExporting] = useState(false);
  const load = useCallback(async () => {
    try {
      const r = await fetch(runId == null ? "/api/admin/observability" : `/api/runs/${runId}/telemetry`);
      if (!r.ok) throw new Error();
      if (runId == null) setOverview(await r.json()); else setReport(await r.json());
      setError(false);
    } catch { setError(true); }
  }, [runId]);
  useEffect(() => {
    setReport(null); setOverview(null); setSelected("");
    void load();
    const timer = setInterval(load, 3000);
    return () => clearInterval(timer);
  }, [load]);
  const data = runId == null ? overview : report;
  const trace = report?.traces.find(t => t.id === selected) ?? report?.traces[0];
  const download = async () => {
    setExporting(true);
    try {
      const r = await fetch(runId == null ? "/api/admin/metrics" : `/api/runs/${runId}/telemetry`);
      if (!r.ok) throw new Error();
      const url = URL.createObjectURL(await r.blob());
      const a = document.createElement("a"); a.href = url;
      a.download = runId == null ? "tracecase-metrics.txt" : `run-${runId}-telemetry.json`;
      a.click(); setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch { setError(true); }
    finally { setExporting(false); }
  };
  if (data && !data.enabled) return null;
  if (!data && !error) return null;
  return <section className="min-w-0 border-y border-[var(--line)] py-4 text-sm">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h2 className="font-medium">执行指标与链路</h2>
      <div className="flex gap-1">
        <Button size="sm" variant="ghost" title="刷新执行指标" aria-label="刷新执行指标" onClick={() => void load()}><RefreshCw size={14} /></Button>
        <Button size="sm" variant="ghost" title="下载指标" aria-label="下载指标" disabled={exporting} onClick={() => void download()}><Download size={14} /></Button>
      </div>
    </div>
    {error && <p role="status" className="mt-2 text-amber-700">指标暂时不可用，已有展示可能不是最新数据。</p>}
    {overview && <div className="mt-3 space-y-4">
      <p className="text-xs text-ink-500">最近 {overview.sample_count} 条链路 / 最多 {overview.sample_limit} 条</p>
      <Facts values={[["物理模型请求", overview.model_requests], ["用量未知请求", overview.usage_unknown_requests],
        ["已知输入 token", overview.known_input_tokens], ["已知输出 token", overview.known_output_tokens],
        ["采集降级链路", overview.degraded_traces], ["未结束观察记录", overview.open_observations],
        ["浏览器占用 / 隔离", `${source(overview.pools.browser.enabled, overview.pools.browser.used)} / ${source(overview.pools.browser.enabled, overview.pools.browser.quarantined)}`],
        ["账号占用 / 隔离", `${source(overview.pools.account.enabled, overview.pools.account.used)} / ${source(overview.pools.account.enabled, overview.pools.account.quarantined)}`],
        ["模型占用 / 隔离", `${source(overview.pools.model.enabled, overview.pools.model.used)} / ${source(overview.pools.model.enabled, overview.pools.model.quarantined)}`],
        ["调度排队", source(overview.sources.scheduler, overview.scheduler.queued ?? 0)],
        ["待投递", source(overview.sources.delivery, (overview.delivery.pending ?? 0)+(overview.delivery.publishing ?? 0)+(overview.delivery.published ?? 0))],
        ["故障待核验", source(overview.sources.recovery, overview.recovery.review ?? 0)],
        ["取消待核验", source(overview.sources.cancellation, overview.cancellation.quarantined ?? 0)],
        ["最旧活动心跳距今", duration(overview.worker_heartbeat_age_max_s == null ? null : overview.worker_heartbeat_age_max_s*1000)]]} />
      <div className="space-y-1 text-xs text-ink-500">
        <p>失败分类（最近 1000 条失败结果）：{Object.entries(overview.error_categories).map(([key, count]) => `${({business:"业务",model:"模型",browser:"浏览器",judge:"裁判",execution:"执行",unknown:"未知"} as Record<string,string>)[key] ?? key} ${count}`).join(" · ")}</p>
        {Object.entries(overview.phase_stats).map(([name, value]) => <p key={name}>{names[name] ?? name} · {value.count} 次 · P95 {duration(value.p95_ms)}</p>)}
      </div>
    </div>}
    {report && <div className="mt-3 space-y-4">
      {!report.traces.length && <p className="text-ink-500">暂无采集数据，耗时、用量与费用未知。</p>}
      {report.truncated && <p className="text-amber-700">仅展示最近 100 条执行链路。</p>}
      <Facts values={[["取消确认延迟", duration(report.cancel_latency_ms)], ["核验恢复间隔", duration(report.recovery_gap_ms)]]} />
      {trace && <>
        <select aria-label="执行链路" className="h-9 w-full min-w-0 rounded border border-[var(--line)] bg-[var(--panel)] px-2 text-sm"
          value={trace.id} onChange={e => setSelected(e.target.value)}>
          {report.traces.map(t => <option key={t.id} value={t.id}>用例 #{t.case_id} · {states[t.state] ?? t.state} · {t.id.slice(0, 8)}</option>)}
        </select>
        <div className="space-y-1 text-xs text-ink-500">
          <p>Trace <span className="break-all">{trace.id}</span></p>
          <p>Worker <span className="break-all">{trace.worker_id}</span></p>
        </div>
        {(trace.degraded || trace.observation_incomplete || trace.dropped_spans > 0) && <p className="text-amber-700">链路记录不完整：{trace.degraded ? "采集降级；" : ""}{trace.observation_incomplete ? "未收到执行结束记录；" : ""}{trace.dropped_spans ? `${trace.dropped_spans} 个事件超出保留上限。` : ""}</p>}
        <Facts values={[["提交至执行入口", duration(trace.queue_ms)], ["执行总耗时", duration(trace.duration_ms)],
          ["物理模型请求", trace.model_requests], ["用量未知请求", trace.usage_unknown_requests],
          ["已知输入 token", trace.known_input_tokens], ["已知输出 token", trace.known_output_tokens],
          ["已知费用估算小计", Object.entries(trace.known_costs).map(([currency, cost]) => `${currency} ${cost}`).join(" · ") || "未知"],
          ["费用未知请求", trace.cost_unknown_requests]]} />
        <details>
          <summary className="cursor-pointer">阶段事件（{trace.spans.length}）</summary>
          <div className="divide-y divide-[var(--line)]">
          {trace.spans.map(event => <details key={event.id} className="py-2">
            <summary className="cursor-pointer break-words">{names[event.name] ?? event.name}{event.attempt_number != null ? ` · 尝试 ${event.attempt_number}` : ""} · {duration(event.duration_ms)} · {states[event.state] ?? event.state}</summary>
            <div className="mt-2 space-y-1 break-all text-xs text-ink-500">
              <div>Span {event.id}{event.parent_id ? ` / Parent ${event.parent_id}` : ""}</div>
              <div>起点 +{duration(event.offset_ms)}{event.attempt_id != null ? ` · Attempt #${event.attempt_id}` : ""}</div>
              {event.phase && <div>阶段 {event.phase} · HTTP {event.http_status ?? "未知"}</div>}
              {event.name === "model_http" && <div>输入 {event.input_tokens ?? "未知"} / 输出 {event.output_tokens ?? "未知"} token</div>}
              {event.endpoint_id && <div>Endpoint {event.endpoint_id} · Model {event.model_id ?? "未知"}</div>}
              {event.provider_request_id_hash && <div>Provider Request {event.provider_request_id_hash}</div>}
              {event.error_type && <div>{event.error_type}</div>}
            </div>
          </details>)}
          </div>
        </details>
      </>}
    </div>}
  </section>;
}
