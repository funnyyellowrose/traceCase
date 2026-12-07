import { createContext, useContext, useEffect, useState, type ReactNode } from "react";
import { api, type AuthUser } from "./api";

type AuthState = {
  loading: boolean;
  authEnabled: boolean;
  localReviewOnly: boolean;
  deliveryWorkflowEnabled: boolean;
  deliveryExecutionEnabled: boolean;
  sharedWorkspace: boolean;
  publicBaseUrl: string;
  gitlabEnabled: boolean;
  feishuEnabled: boolean;
  knowledgeEnabled: boolean;
  memoryEnabled: boolean;
  faultAnalysisEnabled: boolean;
  parallelReviewEnabled: boolean;
  user: AuthUser | null;
  login: (email: string, password: string) => Promise<void>;
  logout: () => Promise<void>;
  refresh: () => Promise<void>;
};

const Ctx = createContext<AuthState>(null as unknown as AuthState);

export function useAuth() {
  return useContext(Ctx);
}

export function AuthProvider({ children }: { children: ReactNode }) {
  const [loading, setLoading] = useState(true);
  const [authEnabled, setAuthEnabled] = useState(false);
  const [localReviewOnly, setLocalReviewOnly] = useState(false);
  const [deliveryWorkflowEnabled, setDeliveryWorkflowEnabled] = useState(false);
  const [deliveryExecutionEnabled, setDeliveryExecutionEnabled] = useState(false);
  const [sharedWorkspace, setSharedWorkspace] = useState(true);
  const [publicBaseUrl, setPublicBaseUrl] = useState("");
  const [gitlabEnabled, setGitlabEnabled] = useState(false);
  const [feishuEnabled, setFeishuEnabled] = useState(false);
  const [knowledgeEnabled, setKnowledgeEnabled] = useState(false);
  const [memoryEnabled, setMemoryEnabled] = useState(false);
  const [faultAnalysisEnabled, setFaultAnalysisEnabled] = useState(false);
  const [parallelReviewEnabled, setParallelReviewEnabled] = useState(false);
  const [user, setUser] = useState<AuthUser | null>(null);

  const refresh = async () => {
    const cfg = await api
      .config()
      .catch(() => ({
        auth_enabled: false,
        local_review_only: false,
        shared_workspace: true,
        public_base_url: "",
        gitlab_enabled: false,
        feishu_enabled: false,
        knowledge_enabled: false,
        memory_enabled: false,
        fault_analysis_enabled: false,
        parallel_review_enabled: false,
      }));
    setAuthEnabled(cfg.auth_enabled);
    setLocalReviewOnly(cfg.local_review_only ?? false);
    setDeliveryWorkflowEnabled("delivery_workflow_enabled" in cfg && !!cfg.delivery_workflow_enabled);
    setDeliveryExecutionEnabled("delivery_execution_enabled" in cfg && !!cfg.delivery_execution_enabled);
    setSharedWorkspace(cfg.shared_workspace);
    setPublicBaseUrl(cfg.public_base_url ?? "");
    setGitlabEnabled(cfg.gitlab_enabled ?? false);
    setFeishuEnabled(cfg.feishu_enabled ?? false);
    setKnowledgeEnabled(cfg.knowledge_enabled ?? false);
    setMemoryEnabled(cfg.memory_enabled ?? false);
    setFaultAnalysisEnabled(cfg.fault_analysis_enabled ?? false);
    setParallelReviewEnabled(cfg.parallel_review_enabled ?? false);
    if (cfg.auth_enabled) setUser(await api.me().catch(() => null));
    else setUser(null);
  };

  useEffect(() => {
    refresh().finally(() => setLoading(false));
  }, []);

  const login = async (email: string, password: string) => {
    setUser(await api.login(email, password));
  };
  const logout = async () => {
    await api.logout().catch(() => {});
    setUser(null);
  };

  return (
    <Ctx.Provider
      value={{
        loading,
        authEnabled,
        localReviewOnly,
        deliveryWorkflowEnabled,
        deliveryExecutionEnabled,
        sharedWorkspace,
        publicBaseUrl,
        gitlabEnabled,
        feishuEnabled,
        knowledgeEnabled,
        memoryEnabled,
        faultAnalysisEnabled,
        parallelReviewEnabled,
        user,
        login,
        logout,
        refresh,
      }}
    >
      {children}
    </Ctx.Provider>
  );
}
