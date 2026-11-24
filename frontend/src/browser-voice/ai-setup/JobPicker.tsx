import { useEffect, useState } from "react";
import { localApi, type AiJob, type AiSetupSummary, type CheckResult, type JobChoice, type ModelOption } from "@/browser-voice/localApi";
import { accountCanDo, accountOptions, checkFor, checkText, describeResolved, resolve, type Draft } from "./plan";

/** Voice models come from the realtime adapters (GET /providers/catalog), not the text catalog. */
export function useVoiceModels(): Record<string, string[]> {
  const [models, setModels] = useState<Record<string, string[]>>({});
  useEffect(() => {
    localApi.providers().then((catalog) => setModels(Object.fromEntries(catalog.items.map((item) => [item.providerKey, item.voiceModels ?? []]))))
      .catch(() => undefined);
  }, []);
  return models;
}

function modelLabel(item: ModelOption): string {
  const notes = [item.toolCall || item.abilities?.includes("tools") ? "uses tools" : null,
    item.input?.includes("image") || item.abilities?.includes("vision") ? "sees images" : null,
    item.contextLimit && item.contextLimit >= 100_000 ? "long memory" : null].filter(Boolean);
  return notes.length ? `${item.modelKey} (${notes.join(", ")})` : item.modelKey;
}

type Props = {
  job: AiJob;
  draft: Draft;
  summary: AiSetupSummary;
  checks: CheckResult[];
  voiceModels: Record<string, string[]>;
  allowSame?: boolean;
  allowOff?: boolean;
  onChange: (choice: JobChoice | null) => void;
  onCheck: () => Promise<void>;
  checking: boolean;
};

/** One job's choice: Same as main assistant, an account and model, or Off; plus its Check. */
export function JobPicker({ job, draft, summary, checks, voiceModels, allowSame = true, allowOff = false, onChange, onCheck, checking }: Props) {
  const choice = draft.jobs[job];
  const resolved = resolve(job, draft, summary);
  const main = resolve("assistant", draft, summary);
  const mainProvider = main && !("off" in main) ? main.providerKey : null;
  const mainCanDo = mainProvider ? accountCanDo(job, mainProvider, main && !("off" in main) ? main.authMethod : null) : false;
  const same = choice?.providerKey === "same";
  const off = choice?.providerKey === "off" || (!!resolved && "off" in resolved && choice === null);
  const options = accountOptions(summary.accounts).filter((item) => accountCanDo(job, item.providerKey, item.authMethod));
  const provider = resolved && !("off" in resolved) ? resolved.providerKey : null;
  const [models, setModels] = useState<ModelOption[]>([]);
  useEffect(() => {
    if (!provider || job === "voice" || provider === "builtin") { setModels([]); return; }
    let live = true;
    localApi.aiModels(provider).then((value) => { if (live) setModels(value.items); }).catch(() => { if (live) setModels([]); });
    return () => { live = false; };
  }, [provider, job]);
  const current = resolved && !("off" in resolved) ? resolved.modelKey ?? "" : "";
  const modelChoices = job === "voice" ? (provider ? voiceModels[provider] ?? [] : []).map((key) => ({ modelKey: key, source: "voice" } as ModelOption)) : models;
  const listed = modelChoices.some((item) => item.modelKey === current) || !current ? modelChoices : [{ modelKey: current, source: "current" } as ModelOption, ...modelChoices];
  const check = checkFor(checks, job, resolved);
  const accountValue = same ? "same" : off ? "off" : resolved && !("off" in resolved) ? `${resolved.providerKey}|${resolved.authMethod ?? ""}` : "";

  function chooseAccount(value: string) {
    if (value === "same") { onChange({ providerKey: "same" }); return; }
    if (value === "off") { onChange({ providerKey: "off" }); return; }
    const [providerKey, authMethod] = value.split("|");
    const option = options.find((item) => item.providerKey === providerKey && item.authMethod === authMethod);
    const model = job === "voice" ? option?.account.voiceModelKey ?? voiceModels[providerKey]?.[0] ?? null : option?.account.modelKey ?? null;
    onChange({ providerKey, authMethod: authMethod || null, modelKey: model });
  }
  function chooseModel(modelKey: string) {
    if (same) { onChange({ providerKey: "same", modelKey }); return; }
    if (resolved && !("off" in resolved)) onChange({ providerKey: resolved.providerKey, authMethod: resolved.authMethod, modelKey });
  }

  return (
    <div className="ai-setup-job">
      <label><span>Account</span>
        <select aria-label={`Account for ${job}`} onChange={(event) => chooseAccount(event.target.value)} value={accountValue}>
          {accountValue === "" ? <option value="">Choose an account</option> : null}
          {allowSame && mainCanDo ? <option value="same">Same as main assistant ({describeResolved(main, summary.accounts)})</option> : null}
          {options.map((item) => <option key={`${item.providerKey}|${item.authMethod}`} value={`${item.providerKey}|${item.authMethod}`}>{item.label}</option>)}
          {allowOff ? <option value="off">Off</option> : null}
        </select>
      </label>
      {resolved && !("off" in resolved) && provider !== "builtin" ? <label><span>Model</span>
        {listed.length ? <select aria-label={`Model for ${job}`} onChange={(event) => chooseModel(event.target.value)} value={current}>
          {listed.map((item) => <option key={item.modelKey} value={item.modelKey}>{modelLabel(item)}</option>)}
        </select> : <input aria-label={`Model for ${job}`} onChange={(event) => chooseModel(event.target.value)} value={current} />}
      </label> : null}
      {allowSame && !mainCanDo && job !== "assistant" ? <p className="browser-voice-form-note">The main assistant's account can't do this job{job === "voice" ? ": voice needs an OpenAI, Google or xAI account" : ""}.</p> : null}
      {resolved && !("off" in resolved) ? <div className="browser-voice-inline-actions">
        <button className="browser-voice-pill" disabled={checking} onClick={() => void onCheck()} type="button">{checking ? "Checking…" : "Check"}</button>
        <span className={`ai-setup-check ${check?.passed ? "is-pass" : check?.passed === false ? "is-fail" : ""}`} role="status">{checkText(check)}</span>
      </div> : null}
    </div>
  );
}
