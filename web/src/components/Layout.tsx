import { LockKeyhole, PanelLeft } from "lucide-react";
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { Outlet, useLocation, useNavigate, useParams } from "react-router-dom";
import { api, type Project } from "../lib/api";
import { useAuth } from "../lib/auth";
import { useOnboarding } from "../lib/useOnboarding";
import { OnboardingFlow } from "./onboarding/OnboardingFlow";
import { CommandPalette } from "./CommandPalette";
import { NotificationBell } from "./NotificationBell";
import { Sidebar } from "./Sidebar";
import { Select } from "./ui";

const SECTION_LABEL: Record<string, string> = {
  workflow: "测试工作流",
  overview: "Overview",
  cases: "Test Cases",
  suites: "Suites",
  runs: "Runs",
  compare: "Compare",
  issues: "Issues",
  knowledge: "Knowledge",
  memory: "Project Memory",
  settings: "Settings",
};

export function Layout() {
  const { localReviewOnly, deliveryWorkflowEnabled, deliveryExecutionEnabled } = useAuth();
  const { pid: pidParam } = useParams();
  const loc = useLocation();
  const navigate = useNavigate();
  const [projects, setProjects] = useState<Project[]>([]);
  const [palette, setPalette] = useState(false);
  const [collapsed, setCollapsed] = useState(() =>
    window.matchMedia("(max-width: 639px)").matches || localStorage.getItem("tp.sidebar") === "collapsed"
  );
  const guide = useOnboarding();

  useEffect(() => {
    const mobile = window.matchMedia("(max-width: 639px)");
    const collapseOnMobile = () => { if (mobile.matches) setCollapsed(true); };
    mobile.addEventListener("change", collapseOnMobile);
    return () => mobile.removeEventListener("change", collapseOnMobile);
  }, []);

  useEffect(() => {
    api.listProjects().then(setProjects).catch(() => {});
  }, [loc.pathname]);

  const toggleSidebar = () =>
    setCollapsed((v) => {
      localStorage.setItem("tp.sidebar", v ? "expanded" : "collapsed");
      return !v;
    });

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setPalette((v) => !v);
      }
      // ⌘/Ctrl+B — the near-universal "toggle sidebar" shortcut
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "b") {
        e.preventDefault();
        toggleSidebar();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const { t } = useTranslation();
  const pid = pidParam ? Number(pidParam) : null;
  const parts = loc.pathname.split("/");
  const section = parts[1] === "projects" ? (parts[3] ?? "overview") : null;
  const current = projects.find((p) => p.id === pid);

  return (
    <div className="flex min-h-screen">
      <Sidebar
        projects={projects}
        pid={pid}
        section={section}
        onSearch={() => setPalette(true)}
        collapsed={collapsed}
        onOpenGuide={guide.start}
      />
      <CommandPalette open={palette} onClose={() => setPalette(false)} projects={projects} pid={pid} />
      <div className="flex min-w-0 flex-1 flex-col">
        <div className="flex h-11 min-w-0 items-center gap-2 border-b border-[var(--line)] px-4 text-sm text-ink-500">
          <button
            onClick={toggleSidebar}
            title={`${t(collapsed ? "Expand sidebar" : "Collapse sidebar")} ⌘B`}
            aria-label={t(collapsed ? "Expand sidebar" : "Collapse sidebar")}
            className="-ml-1 rounded p-1 text-ink-500 hover:bg-[var(--panel2)] hover:text-ink-900"
          >
            <PanelLeft className="h-4 w-4" />
          </button>
          <span className="hidden text-ink-700 sm:inline">TraceCase</span>
          {pid == null ? (
            <>
              <span>/</span>
              <span className="text-ink-900">{t("Projects")}</span>
            </>
          ) : (
            <>
              <span>/</span>
              <div className="min-w-0 max-w-28 sm:max-w-xs">
              <Select
                variant="bare"
                className="max-w-full whitespace-nowrap [&>span:first-child]:truncate [&>span:last-child]:shrink-0"
                value={String(pid)}
                onChange={(e) => navigate(`/projects/${e.target.value}/${section ?? "overview"}`)}
              >
                {projects.map((p) => (
                  <option key={p.id} value={p.id}>
                    {p.name}
                  </option>
                ))}
              </Select>
              </div>
              <span>/</span>
              <span className="truncate text-ink-900">{t(SECTION_LABEL[section ?? "overview"] ?? section ?? "")}</span>
            </>
          )}
          <span className="ml-2 truncate text-ink-500">{current?.base_url ?? ""}</span>
          <div className="ml-auto">
            <NotificationBell />
          </div>
        </div>
        {(localReviewOnly || deliveryWorkflowEnabled) && (
          <div role="status" className="flex items-center gap-2 border-b border-[var(--line)] bg-[var(--panel2)] px-4 py-2 text-xs text-ink-700 sm:px-8">
            <LockKeyhole className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
            <span>{localReviewOnly ? "只读预览" : deliveryExecutionEnabled ? "资产与人工工作流 · 受控网页执行已启用" : "资产与人工工作流 · 网页执行未开放"}</span>
          </div>
        )}
        <main className="flex-1 overflow-auto">
          <div className="mx-auto max-w-6xl px-4 py-6 sm:px-8 sm:py-8">
            <Outlet />
          </div>
        </main>
      </div>
      {guide.open && <OnboardingFlow onClose={guide.close} />}
    </div>
  );
}
