/** AI setup's draft and the rules shared by the wizard and the AI & Voice summary (no React). */
import type { AiAccount, AiJob, AiSetupSummary, CheckResult, EffectiveJob, JobChoice } from "@/browser-voice/localApi";

export const JOB_ORDER: AiJob[] = ["assistant", "background", "voice", "web_search", "routing", "transcription", "embeddings"];

export const JOB_LABELS: Record<AiJob, string> = {
  assistant: "Main assistant",
  background: "Background work",
  voice: "Voice",
  web_search: "Web search",
  routing: "Faster tool choice",
  transcription: "Live transcription",
  embeddings: "Memory search",
};

export const JOB_HELP: Record<AiJob, string> = {
  assistant: "Chat, Link chat, the coordinator, specialists and routines.",
  background: "Routines, specialists, memory and Decisions learning, summaries, chat titles, help, generated cards and the phone call's helper.",
  voice: "Browser voice and Link phone calls.",
  web_search: "Lets Vault look things up online.",
  routing: "Picks the right tool while you type or speak, so answers start sooner.",
  transcription: "Shows your words while you speak in voice calls.",
  embeddings: "Finds saved memories. Runs on this computer (private).",
};

/** Accounts with an adapter for jobs that need one (backend credentials._JOB_PROVIDERS). */
export const REALTIME_PROVIDERS = new Set(["openai", "xai", "gemini"]);
export const WEB_SEARCH_PROVIDERS = new Set(["openai", "xai", "gemini"]);
const OAUTH_METHOD: Record<string, string> = { openai: "chatgpt_oauth", gemini: "gemini_oauth", xai: "xai_oauth" };

/** One way to use an account: OpenAI can be both a ChatGPT sign-in and an API key. */
export type AccountOption = { providerKey: string; authMethod: string; label: string; account: AiAccount };

export function accountOptions(accounts: AiAccount[]): AccountOption[] {
  const options: AccountOption[] = [];
  for (const account of accounts) {
    const oauth = OAUTH_METHOD[account.providerKey];
    if (oauth && account.oauthConnected) options.push({ providerKey: account.providerKey, authMethod: oauth, label: accountLabel(account.providerKey, oauth, account), account });
    if (account.apiKeyConnected) options.push({ providerKey: account.providerKey, authMethod: "api_key", label: accountLabel(account.providerKey, "api_key", account), account });
  }
  return options;
}

export function accountLabel(providerKey: string, authMethod?: string | null, account?: AiAccount | null): string {
  if (providerKey === "same") return "Same as main assistant";
  if (providerKey === "off") return "Off";
  if (providerKey === "builtin") return "On this computer";
  if (account?.displayName) return account.displayName;
  const names: Record<string, string> = { openai: "OpenAI", gemini: "Google Gemini", xai: "xAI", anthropic: "Anthropic",
    "amazon-bedrock": "Amazon Bedrock", "google-vertex": "Google Vertex", azure: "Azure OpenAI", openrouter: "OpenRouter",
    ollama: "Ollama", lmstudio: "LM Studio" };
  if (authMethod === "chatgpt_oauth") return "ChatGPT sign-in";
  if (authMethod === "gemini_oauth") return "Google sign-in";
  if (authMethod === "xai_oauth") return "xAI sign-in";
  const name = names[providerKey] ?? providerKey;
  return authMethod === "api_key" && OAUTH_METHOD[providerKey] ? `${name} API key` : name;
}

/** The draft the wizard edits. null for a job keeps today's behaviour (no saved choice). */
export type Draft = { mainForAll: boolean; jobs: Record<AiJob, JobChoice | null> };

export function draftFrom(summary: AiSetupSummary): Draft {
  const jobs = {} as Record<AiJob, JobChoice | null>;
  for (const job of JOB_ORDER) jobs[job] = summary.jobs[job] ? { ...summary.jobs[job]! } : null;
  return { mainForAll: true, jobs };
}

export const DRAFT_KEY = "resono_vault_ai_setup_draft";

export function savedDraft(): Draft | null {
  try {
    const value = JSON.parse(sessionStorage.getItem(DRAFT_KEY) || "null") as Draft | null;
    return value && typeof value === "object" && value.jobs ? value : null;
  } catch { return null; }
}

/** What a job would run on with this draft: provider, sign-in method and model, or off. */
export type Resolved = { providerKey: string; authMethod: string | null; modelKey: string | null } | { off: true } | null;

export function resolve(job: AiJob, draft: Draft, summary: AiSetupSummary): Resolved {
  const choice = draft.jobs[job];
  if (job === "embeddings") return { providerKey: "builtin", authMethod: null, modelKey: null };
  if (!choice) return fromEffective(summary.effective[job]);
  if (choice.providerKey === "off") return { off: true };
  if (choice.providerKey === "same") {
    const main = resolve("assistant", draft, summary);
    if (!main || "off" in main) return main;
    return { ...main, modelKey: choice.modelKey || main.modelKey };
  }
  return { providerKey: choice.providerKey, authMethod: choice.authMethod ?? null, modelKey: choice.modelKey ?? null };
}

function fromEffective(effective: EffectiveJob | undefined): Resolved {
  if (!effective || effective.unavailable) return null;
  if (effective.off || effective.on === false) return { off: true };
  return { providerKey: effective.providerKey ?? "", authMethod: effective.authMethod ?? null, modelKey: effective.modelKey ?? null };
}

/** Whether the job can run on this account at all (the backend refuses the rest on save). */
export function accountCanDo(job: AiJob, providerKey: string, authMethod: string | null): boolean {
  if (job === "voice") return REALTIME_PROVIDERS.has(providerKey);
  if (job === "web_search") return WEB_SEARCH_PROVIDERS.has(providerKey);
  if (job === "transcription") return providerKey === "openai" && authMethod === "api_key";
  if (job === "embeddings") return providerKey === "builtin";
  return true;
}

export function checkFor(checks: CheckResult[], job: AiJob, resolved: Resolved): CheckResult | undefined {
  if (!resolved || "off" in resolved) return undefined;
  return checks.find((item) => item.job === job && item.providerKey === resolved.providerKey
    && (item.modelKey === (resolved.modelKey ?? "")) && (!resolved.authMethod || item.authMethod === resolved.authMethod));
}

export function describeResolved(resolved: Resolved, accounts: AiAccount[]): string {
  if (!resolved) return "Not available";
  if ("off" in resolved) return "Off";
  if (resolved.providerKey === "builtin") return "On this computer";
  const account = accounts.find((item) => item.providerKey === resolved.providerKey) ?? null;
  return [accountLabel(resolved.providerKey, resolved.authMethod, account), resolved.modelKey].filter(Boolean).join(" · ");
}

export function checkText(check: CheckResult | undefined): string {
  if (!check) return "Not checked yet";
  if (check.passed === null) return check.reason ?? "Checked later";
  if (!check.passed) return check.reason ?? "Check failed";
  const day = check.checkedAt ? new Date(check.checkedAt) : null;
  const today = day && day.toDateString() === new Date().toDateString();
  return `✓ checked ${today ? "today" : day ? day.toLocaleDateString() : ""}`.trim() + (check.reason ? ` (${check.reason})` : "");
}

/** The jobs "Use my main assistant's account for everything" fills in after the main check. */
export function fillFromMain(draft: Draft, summary: AiSetupSummary, voiceModel: string | null): Draft {
  const main = resolve("assistant", draft, summary);
  if (!main || "off" in main) return draft;
  const jobs = { ...draft.jobs, background: { providerKey: "same" } as JobChoice };
  jobs.voice = REALTIME_PROVIDERS.has(main.providerKey) ? { providerKey: "same", modelKey: voiceModel } : { providerKey: "off" };
  jobs.web_search = WEB_SEARCH_PROVIDERS.has(main.providerKey) ? { providerKey: "same" } : { providerKey: "off" };
  return { ...draft, jobs };
}
