import { useEffect, useMemo, useState } from "react";
import { localApi, type AiJob, type AiSetupSummary, type CheckResult, type JobChoice } from "@/browser-voice/localApi";
import { AccountsPage } from "./AccountsPage";
import { JobPicker, useVoiceModels } from "./JobPicker";
import {
  DRAFT_KEY, JOB_HELP, JOB_LABELS, JOB_ORDER, checkFor, checkText, describeResolved, draftFrom, fillFromMain, resolve, savedDraft,
  type Draft,
} from "./plan";

export type WizardPage = "intro" | "accounts" | "assistant" | "background" | "voice" | "extras" | "summary";
const PAGES: WizardPage[] = ["intro", "accounts", "assistant", "background", "voice", "extras", "summary"];
const PAGE_JOBS: Partial<Record<WizardPage, AiJob[]>> = {
  assistant: ["assistant"], background: ["background"], voice: ["voice"], extras: ["web_search", "routing", "transcription"],
};
const JOB_NUMBER: Partial<Record<WizardPage, string>> = {
  assistant: "Job 1 of 5", background: "Job 2 of 5", voice: "Job 3 of 5", extras: "Jobs 4 and 5",
};

type Props = {
  /** saved: Finish wrote the choices; false: the wizard closed and nothing changed. */
  onDone: (saved: boolean) => void;
  isOwner: boolean;
  startPage?: WizardPage;
};

/** AI setup (PROV-WIZARD): accounts, then one page per job, then Finish writes every choice at once. */
export function AiSetupWizard({ onDone, isOwner, startPage = "intro" }: Props) {
  const [summary, setSummary] = useState<AiSetupSummary | null>(null);
  const [original, setOriginal] = useState<Draft | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [checks, setChecks] = useState<CheckResult[]>([]);
  const [page, setPage] = useState<WizardPage>(startPage);
  const [checking, setChecking] = useState<AiJob | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const voiceModels = useVoiceModels();

  async function load(keepDraft: boolean) {
    const value = await localApi.aiSetup();
    setSummary(value);
    setChecks(value.checks);
    const fresh = draftFrom(value);
    setOriginal(fresh);
    if (!keepDraft) setDraft(savedDraft() ?? fresh);
  }
  useEffect(() => { load(false).catch((caught) => setError(caught instanceof Error ? caught.message : "AI setup could not be loaded.")); }, []);
  useEffect(() => { if (draft) sessionStorage.setItem(DRAFT_KEY, JSON.stringify(draft)); }, [draft]);

  const changed = useMemo(() => {
    if (!draft || !original) return new Set<AiJob>();
    return new Set(JOB_ORDER.filter((job) => JSON.stringify(draft.jobs[job]) !== JSON.stringify(original.jobs[job])));
  }, [draft, original]);

  if (error && !summary) return <div className="browser-voice-management-error" role="alert">{error}</div>;
  if (!summary || !draft || !original) return <p role="status">Loading AI setup…</p>;

  const setJob = (job: AiJob, choice: JobChoice | null) => setDraft((value) => value ? { ...value, jobs: { ...value.jobs, [job]: choice } } : value);

  async function runCheck(job: AiJob, current: Draft = draft!): Promise<CheckResult | null> {
    const resolved = resolve(job, current, summary!);
    if (!resolved || "off" in resolved) return null;
    setChecking(job); setError(null);
    try {
      const result = await localApi.aiCheck({ job, providerKey: resolved.providerKey, modelKey: resolved.modelKey ?? "",
        authMethod: resolved.authMethod });
      setChecks((items) => [result, ...items.filter((item) => !(item.job === result.job && item.providerKey === result.providerKey
        && item.modelKey === result.modelKey && item.authMethod === result.authMethod))]);
      return result;
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "The check could not run.");
      return null;
    } finally { setChecking(null); }
  }

  function go(next: WizardPage) { setError(null); setPage(next); }
  const nextPage = (from: WizardPage) => PAGES[Math.min(PAGES.indexOf(from) + 1, PAGES.length - 1)];

  function keepCurrent() {
    for (const job of PAGE_JOBS[page] ?? []) setJob(job, original!.jobs[job]);
    go(nextPage(page));
  }

  async function nextFromAssistant() {
    const resolved = resolve("assistant", draft!, summary!);
    if (!resolved || "off" in resolved) { setError("Choose an account and a model for the main assistant."); return; }
    const existing = checkFor(checks, "assistant", resolved);
    const result = existing?.passed ? existing : await runCheck("assistant");
    if (!result?.passed) { setError(result?.reason ? `The main assistant needs a passing check: ${result.reason}` : "The main assistant needs a passing check."); return; }
    if (!draft!.mainForAll) { go("background"); return; }
    // Same account for everything it can do: fill in the other jobs, check them, go to the summary.
    const account = summary!.accounts.find((item) => item.providerKey === resolved.providerKey);
    const filled = fillFromMain(draft!, summary!, account?.voiceModelKey ?? voiceModels[resolved.providerKey]?.[0] ?? null);
    setDraft(filled);
    for (const job of ["background", "voice", "web_search"] as AiJob[]) await runCheck(job, filled);
    go("summary");
  }

  async function finish() {
    setSaving(true); setError(null);
    try {
      await localApi.aiSaveJobs(draft!.jobs);
      sessionStorage.removeItem(DRAFT_KEY);
      onDone(true);
    } catch (caught) { setError(caught instanceof Error ? caught.message : "AI setup could not be saved."); }
    finally { setSaving(false); }
  }

  function close() { sessionStorage.removeItem(DRAFT_KEY); onDone(false); }

  const transcription = resolve("transcription", draft, summary);
  const transcriptionOn = !!transcription && !("off" in transcription);
  const mainResolved = resolve("assistant", draft, summary);
  const mainCheck = checkFor(checks, "assistant", mainResolved);
  const pageChanged = (PAGE_JOBS[page] ?? []).some((job) => changed.has(job));
  const index = PAGES.indexOf(page);

  return (
    <section aria-label="AI setup" className="ai-setup">
      <ol aria-label="AI setup steps" className="ai-setup-steps">
        {PAGES.map((item, position) => <li aria-current={item === page ? "step" : undefined} className={position < index ? "is-done" : ""} key={item}>{position + 1}</li>)}
      </ol>
      {page === "intro" ? <div className="ai-setup-page">
        <h3>How Vault uses AI</h3>
        <p><strong>Accounts</strong> are the AI services Vault is signed in to: a ChatGPT sign-in, an API key, or a model server on this computer.</p>
        <p><strong>Jobs</strong> are the kinds of work Vault does. Each job uses one account and one model, and one account can do several jobs.</p>
        <div className="ai-setup-switch">
          <button aria-label="Use my main assistant's account for everything it can do" aria-pressed={draft.mainForAll} className="browser-voice-agent-switch" onClick={() => setDraft({ ...draft, mainForAll: !draft.mainForAll })} role="switch" type="button"><span /></button>
          <span><strong>Use my main assistant's account for everything it can do</strong><small>Recommended. Turn off to mix accounts, for example a local model for background work.</small></span>
        </div>
      </div> : null}
      {page === "accounts" ? <AccountsPage accounts={summary.accounts} isOwner={isOwner} onAccountsChanged={() => load(true)} /> : null}
      {page === "assistant" || page === "background" || page === "voice" ? <div className="ai-setup-page">
        <p className="ai-setup-part">{JOB_NUMBER[page]}</p>
        <h3>{JOB_LABELS[page as AiJob]}</h3>
        <p>{JOB_HELP[page as AiJob]}{page === "background" ? " This runs while you are away, so a cheaper or local model saves most of the cost." : ""}</p>
        <JobPicker allowOff={page === "voice"} allowSame={page !== "assistant"} checking={checking === page} checks={checks} draft={draft}
          job={page as AiJob} onChange={(choice) => setJob(page as AiJob, choice)} onCheck={async () => { await runCheck(page as AiJob); }}
          summary={summary} voiceModels={voiceModels} />
      </div> : null}
      {page === "extras" ? <div className="ai-setup-page">
        <p className="ai-setup-part">{JOB_NUMBER.extras}</p>
        <h3>Extras</h3>
        {(["web_search", "routing"] as AiJob[]).map((job) => <div className="ai-setup-extra" key={job}>
          <h4>{JOB_LABELS[job]}</h4><p>{JOB_HELP[job]}</p>
          <JobPicker allowOff checking={checking === job} checks={checks} draft={draft} job={job} onChange={(choice) => setJob(job, choice)}
            onCheck={async () => { await runCheck(job); }} summary={summary} voiceModels={voiceModels} />
        </div>)}
        <div className="ai-setup-extra">
          <h4>{JOB_LABELS.transcription}</h4><p>{JOB_HELP.transcription} Needs an OpenAI API key.</p>
          <div className="ai-setup-switch">
            <button aria-label="Live transcription" aria-pressed={transcriptionOn} className="browser-voice-agent-switch"
              onClick={() => setJob("transcription", transcriptionOn ? { providerKey: "off" }
                : original.jobs.transcription?.providerKey === "off" ? { providerKey: "openai", authMethod: "api_key", modelKey: "gpt-live-transcribe" }
                : original.jobs.transcription)}
              role="switch" type="button"><span /></button>
            <span><small>{summary.accounts.some((item) => item.providerKey === "openai" && item.apiKeyConnected) ? "Uses your OpenAI API key." : "Add an OpenAI API key on the Accounts page to use it."}</small></span>
          </div>
        </div>
        <div className="ai-setup-extra">
          <h4>{JOB_LABELS.embeddings}</h4><p>{JOB_HELP.embeddings}</p>
        </div>
      </div> : null}
      {page === "summary" ? <div className="ai-setup-page">
        <h3>Summary</h3>
        <ul className="ai-setup-summary">
          {JOB_ORDER.map((job) => {
            const resolved = resolve(job, draft, summary);
            const same = draft.jobs[job]?.providerKey === "same";
            return <li key={job}><strong>{JOB_LABELS[job]}</strong>
              <span>{same ? `Same as main assistant · ${describeResolved(resolved, summary.accounts)}` : describeResolved(resolved, summary.accounts)}</span>
              {job !== "embeddings" && resolved && !("off" in resolved) ? <small>{checkText(checkFor(checks, job, resolved))}</small> : null}
            </li>;
          })}
        </ul>
        {!mainCheck?.passed ? <p className="browser-voice-management-error" role="alert">The main assistant needs a passing check before you can finish.</p> : null}
      </div> : null}
      {error ? <div className="browser-voice-management-error" role="alert">{error}</div> : null}
      <div className="browser-voice-onboarding-actions ai-setup-footer">
        {index > 0 ? <button className="browser-voice-pill browser-voice-pill-muted" onClick={() => go(PAGES[index - 1])} type="button">Back</button> : null}
        {page === "intro" ? <button className="browser-voice-pill browser-voice-pill-muted" onClick={close} type="button">Skip setup and keep everything as it is</button> : null}
        {page === "summary" ? <>
          <button className="browser-voice-pill browser-voice-pill-muted" onClick={close} type="button">Cancel</button>
          <button className="browser-voice-submit" disabled={saving || !mainCheck?.passed} onClick={() => void finish()} type="button">{saving ? "Saving…" : "Finish"}</button>
        </> : page === "assistant" ? <>
          {mainCheck?.passed && !pageChanged ? <button className="browser-voice-pill browser-voice-pill-muted" onClick={keepCurrent} type="button">Keep current and continue</button> : null}
          <button className="browser-voice-submit" disabled={checking !== null} onClick={() => void nextFromAssistant()} type="button">{checking ? "Checking…" : "Next"}</button>
        </> : <>
          {page !== "intro" && page !== "accounts" ? <button className="browser-voice-pill browser-voice-pill-muted" onClick={keepCurrent} type="button">Keep current and continue</button> : null}
          <button className="browser-voice-submit" onClick={() => go(nextPage(page))} type="button">Next</button>
        </>}
      </div>
    </section>
  );
}
