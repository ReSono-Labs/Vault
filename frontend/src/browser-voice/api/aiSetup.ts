import { request } from "./request";

/** The kinds of work Vault does; each uses one account and one model (backend providers/jobs.py). */
export type AiJob = "assistant" | "background" | "voice" | "web_search" | "routing" | "transcription" | "embeddings";

export type AiAccount = {
  providerKey: string;
  access: "shared" | "personal";
  authMethod: string;
  apiKeyConnected: boolean;
  oauthConnected: boolean;
  modelKey: string;
  voiceModelKey: string | null;
  displayName: string | null;
  baseUrl: string | null;
  kind: "custom" | "local" | "cloud" | null;
  settings: Record<string, string>;
};

/** A saved job choice. providerKey "same" follows the main assistant; "off" turns the job off. */
export type JobChoice = { providerKey: string; authMethod?: string | null; modelKey?: string | null };

export type EffectiveJob = {
  providerKey?: string;
  authMethod?: string;
  modelKey?: string | null;
  assigned?: boolean;
  off?: boolean;
  on?: boolean;
  unavailable?: boolean;
};

export type CheckResult = {
  job: AiJob;
  providerKey: string;
  authMethod: string;
  modelKey: string;
  passed: boolean | null;
  reason: string | null;
  measuredMs: number | null;
  detail: Record<string, unknown>;
  checkedAt: string | null;
  reused: boolean;
  current?: boolean;
};

export type AiSetupSummary = {
  accounts: AiAccount[];
  jobs: Record<AiJob, JobChoice | null>;
  effective: Record<AiJob, EffectiveJob>;
  selectedProviderKey: string;
  checks: CheckResult[];
  catalogFetched: string;
};

export type CatalogProvider = {
  providerKey: string;
  name: string;
  baseUrl: string | null;
  doc: string | null;
  models: number;
  reachable: boolean;
  adapter: "sign_in" | "any_llm" | "openai_compatible" | null;
  settings: string[];
  needsAddress: boolean;
  secretLabel: string;
};

export type ModelOption = {
  modelKey: string;
  name?: string;
  abilities?: string[];
  toolCall?: boolean;
  structuredOutput?: boolean | null;
  input?: string[];
  output?: string[];
  contextLimit?: number | null;
  source: string;
};

export type LocalServer = {
  kind: "ollama" | "lmstudio" | "openai_compatible";
  displayName: string;
  baseUrl: string;
  models: Array<{ modelKey: string; abilities: string[]; contextLimit: number | null }>;
};

export type NewAccount = {
  providerKey: string;
  modelKey: string;
  apiKey?: string;
  baseUrl?: string;
  displayName?: string;
  kind?: "custom" | "local" | "cloud";
  settings?: Record<string, string>;
};

export const aiSetupApi = {
  aiSetup: () => request<AiSetupSummary>("/providers/ai-setup"),
  aiCatalog: (query = "") =>
    request<{ items: CatalogProvider[] }>(`/providers/ai-setup/catalog${query ? `?q=${encodeURIComponent(query)}` : ""}`),
  aiModels: (providerKey: string) =>
    request<{ items: ModelOption[] }>(`/providers/ai-setup/models?providerKey=${encodeURIComponent(providerKey)}`),
  aiLocalServers: () => request<{ items: LocalServer[] }>("/providers/ai-setup/local"),
  aiDescribeServer: (baseUrl: string, kind: "local" | "custom", apiKey?: string) =>
    request<LocalServer>("/providers/ai-setup/local/describe", {
      method: "POST", body: JSON.stringify({ baseUrl, kind, ...(apiKey ? { apiKey } : {}) }),
    }),
  aiAddAccount: (value: NewAccount) =>
    request<{ accounts: AiAccount[] }>("/providers/ai-setup/accounts", { method: "POST", body: JSON.stringify(value) }),
  aiRemoveAccount: (providerKey: string) =>
    request<{ accounts: AiAccount[] }>(`/providers/ai-setup/accounts/${encodeURIComponent(providerKey)}`, { method: "DELETE" }),
  aiCheck: (value: { job: AiJob; providerKey: string; modelKey: string; authMethod?: string | null; force?: boolean }) =>
    request<CheckResult>("/providers/ai-setup/checks", { method: "POST", body: JSON.stringify(value) }),
  aiSaveJobs: (jobs: Partial<Record<AiJob, JobChoice | null>>) =>
    request<{ jobs: Record<AiJob, JobChoice | null> }>("/providers/ai-setup/jobs", { method: "PUT", body: JSON.stringify({ jobs }) }),
};
