import { useEffect, useState } from "react";
import { localApi, type AiJob, type AiSetupSummary, type CheckResult, type ModelOption } from "@/browser-voice/localApi";
import { AiSetupWizard, type WizardPage } from "./AiSetupWizard";
import { useVoiceModels } from "./JobPicker";
import { JOB_LABELS, JOB_ORDER, checkFor, checkText, describeResolved, draftFrom, resolve, type Resolved } from "./plan";

const EDIT_PAGE: Record<AiJob, WizardPage> = {
  assistant: "assistant", background: "background", voice: "voice", web_search: "extras", routing: "extras",
  transcription: "extras", embeddings: "extras",
};

/** Connections → AI & Voice: what each job runs on. Models can change within the same account
 *  (each with a Check); changing accounts happens only in AI setup (owner, 2026-11-24). */
export function AiSetupSummaryPanel({ isOwner }: { isOwner: boolean }) {
  const [summary, setSummary] = useState<AiSetupSummary | null>(null);
  const [checks, setChecks] = useState<CheckResult[]>([]);
  const [wizard, setWizard] = useState<WizardPage | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [checking, setChecking] = useState<AiJob | null>(null);
  const voiceModels = useVoiceModels();

  async function load() {
    const value = await localApi.aiSetup();
    setSummary(value); setChecks(value.checks);
  }
  useEffect(() => { load().catch((caught) => setError(caught instanceof Error ? caught.message : "AI setup could not be loaded.")); }, []);

  if (wizard) return <AiSetupWizard isOwner={isOwner} onDone={(saved) => { setWizard(null); if (saved) setMessage("AI setup saved."); void load(); }} startPage={wizard} />;
  if (!summary) return error ? <div className="browser-voice-management-error" role="alert">{error}</div> : <p role="status">Loading AI setup…</p>;

  const draft = draftFrom(summary);

  async function check(job: AiJob, resolved: Resolved) {
    if (!resolved || "off" in resolved) return;
    setChecking(job); setError(null);
    try {
      const result = await localApi.aiCheck({ job, providerKey: resolved.providerKey, modelKey: resolved.modelKey ?? "", authMethod: resolved.authMethod, force: true });
      setChecks((items) => [result, ...items.filter((item) => !(item.job === job && item.providerKey === result.providerKey && item.modelKey === result.modelKey))]);
    } catch (caught) { setError(caught instanceof Error ? caught.message : "The check could not run."); }
    finally { setChecking(null); }
  }

  async function changeModel(job: AiJob, resolved: Resolved, modelKey: string) {
    if (!resolved || "off" in resolved) return;
    setError(null); setMessage(null);
    const same = summary!.jobs[job]?.providerKey === "same";
    try {
      await localApi.aiSaveJobs({ [job]: same ? { providerKey: "same", modelKey }
        : { providerKey: resolved.providerKey, authMethod: resolved.authMethod, modelKey } });
      await load();
      setMessage(`${JOB_LABELS[job]} now uses ${modelKey}. Run Check to confirm it works.`);
    } catch (caught) { setError(caught instanceof Error ? caught.message : "The model could not be changed."); }
  }

  return (
    <div className="ai-setup-summary-panel">
      <div className="browser-voice-section-head"><div><h3>AI setup</h3><p>Which account and model each kind of work uses. Change accounts in AI setup.</p></div>
        <button className="browser-voice-submit" onClick={() => setWizard("intro")} type="button">Change setup</button></div>
      <ul className="ai-setup-summary">
        {JOB_ORDER.map((job) => <SummaryRow checking={checking === job} checks={checks} job={job} key={job}
          onChangeModel={(resolved, model) => void changeModel(job, resolved, model)} onCheck={(resolved) => void check(job, resolved)}
          onEdit={() => setWizard(EDIT_PAGE[job])} resolved={resolve(job, draft, summary)} same={summary.jobs[job]?.providerKey === "same"}
          summary={summary} voiceModels={voiceModels} />)}
      </ul>
      {message ? <div className="browser-voice-management-message" role="status">{message}</div> : null}
      {error ? <div className="browser-voice-management-error" role="alert">{error}</div> : null}
    </div>
  );
}

type RowProps = {
  job: AiJob; resolved: Resolved; same: boolean; summary: AiSetupSummary; checks: CheckResult[]; checking: boolean;
  voiceModels: Record<string, string[]>; onChangeModel: (resolved: Resolved, model: string) => void;
  onCheck: (resolved: Resolved) => void; onEdit: () => void;
};

function SummaryRow({ job, resolved, same, summary, checks, checking, voiceModels, onChangeModel, onCheck, onEdit }: RowProps) {
  const active = resolved && !("off" in resolved) && resolved.providerKey !== "builtin" && job !== "transcription";
  const provider = active ? resolved.providerKey : null;
  const [models, setModels] = useState<ModelOption[]>([]);
  useEffect(() => {
    if (!provider || job === "voice") return;
    let live = true;
    localApi.aiModels(provider).then((value) => { if (live) setModels(value.items); }).catch(() => undefined);
    return () => { live = false; };
  }, [provider, job]);
  const current = active ? resolved.modelKey ?? "" : "";
  const keys = job === "voice" ? (provider ? voiceModels[provider] ?? [] : []) : models.map((item) => item.modelKey);
  const options = current && !keys.includes(current) ? [current, ...keys] : keys;
  return (
    <li>
      <strong>{JOB_LABELS[job]}</strong>
      <span>{same ? "Same as main assistant · " : ""}{describeResolved(resolved, summary.accounts)}</span>
      {active ? <span className="browser-voice-inline-actions">
        {options.length > 1 ? <select aria-label={`${JOB_LABELS[job]} model`} onChange={(event) => onChangeModel(resolved, event.target.value)} value={current}>
          {options.map((key) => <option key={key} value={key}>{key}</option>)}
        </select> : null}
        <button className="browser-voice-pill" disabled={checking} onClick={() => onCheck(resolved)} type="button">{checking ? "Checking…" : "Check"}</button>
        <small>{checkText(checkFor(checks, job, resolved))}</small>
      </span> : null}
      <button className="browser-voice-text-action" onClick={onEdit} type="button">Edit</button>
    </li>
  );
}
