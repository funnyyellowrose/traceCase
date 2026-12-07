import { Download } from "lucide-react";
import type { ExecutionDiagnosis as Diagnosis } from "../lib/api";

export const diagnosisCategories: Record<string, string> = {
  business: "业务判定", model: "模型服务", browser: "浏览器", judge: "裁判",
  execution: "执行控制", unknown: "未分类",
};

export function ExecutionDiagnosis({ diagnosis: d }: { diagnosis: Diagnosis }) {
  const download = () => {
    const url = URL.createObjectURL(new Blob([JSON.stringify(d, null, 2)], { type: "application/json" }));
    const a = document.createElement("a");
    a.href = url;
    a.download = `diagnosis-${d.code}.json`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };
  return (
    <section className="mt-4 border-y border-[var(--line)] py-4 text-sm break-words">
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <h3 className="font-semibold">{d.title}</h3>
          <p className="mt-1 text-xs text-ink-500">{diagnosisCategories[d.category]} · {d.phase} · v{d.schema_version}</p>
        </div>
        <button type="button" onClick={download} title="下载诊断 JSON" aria-label="下载诊断 JSON"
          className="grid h-8 w-8 shrink-0 place-items-center rounded border border-[var(--line)] hover:bg-[var(--panel2)]">
          <Download size={16} />
        </button>
      </div>
      <p className="mt-3">{d.summary}</p>
      <p className="mt-2 text-ink-500">{d.impact.explanation}</p>
      {d.suggestions.length > 0 && <ul className="mt-3 list-disc space-y-1 pl-5">{d.suggestions.map(s => <li key={s}>{s}</li>)}</ul>}
      <details className="mt-3">
        <summary className="cursor-pointer text-ink-700">技术详情与证据</summary>
        <dl className="mt-3 grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-2 text-xs">
          {Object.entries({ "错误码": d.code, "HTTP 状态": d.details.http_status,
            "请求尝试次数": d.details.attempts, "执行耗时 (ms)": d.details.elapsed_ms,
            "单请求时限 (ms)": d.details.request_timeout_ms, "终止原因": d.details.termination_reason,
            "来源": d.source }).map(([k, v]) => <div key={k} className="contents"><dt className="text-ink-500">{k}</dt><dd className="min-w-0 break-all">{v ?? "未知"}</dd></div>)}
        </dl>
        <ul className="mt-3 space-y-2 text-xs">{d.evidence.map((e, i) => <li key={i}>{e.reference ? `${e.reference} · ` : ""}{e.observation}</li>)}</ul>
        <pre className="mt-3 max-h-64 overflow-auto bg-[var(--panel2)] p-3 text-xs">{JSON.stringify(d, null, 2)}</pre>
      </details>
    </section>
  );
}
