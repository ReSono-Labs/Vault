import { useEffect, useState, type FormEvent } from "react";
import { localApi, type AiAccount, type CatalogProvider, type LocalServer } from "@/browser-voice/localApi";
import { accountLabel } from "./plan";

type Props = {
  accounts: AiAccount[];
  isOwner: boolean;
  onAccountsChanged: () => Promise<void>;
};

const SIGN_IN_KEYS = new Set(["openai", "gemini", "xai"]);

const SIGN_IN = [
  { providerKey: "openai", label: "ChatGPT" },
  { providerKey: "gemini", label: "Google" },
  { providerKey: "xai", label: "xAI" },
] as const;

function statusText(account: AiAccount): string {
  const ways = account.kind === "local" ? ["local server"]
    : [account.oauthConnected ? "signed in" : null, account.apiKeyConnected ? "API key" : null].filter(Boolean);
  return [account.access === "personal" ? "Personal" : "Shared", ways.join(" and ") || "Connected",
    account.baseUrl ? account.baseUrl : null].filter(Boolean).join(" · ");
}

/** Page 2: accounts Vault is signed in to, local servers found on this computer, and adding more. */
export function AccountsPage({ accounts, isOwner, onAccountsChanged }: Props) {
  const [found, setFound] = useState<LocalServer[] | null>(null);
  const [query, setQuery] = useState("");
  const [results, setResults] = useState<CatalogProvider[]>([]);
  const [adding, setAdding] = useState<CatalogProvider | "server" | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let live = true;
    localApi.aiLocalServers().then((value) => { if (live) setFound(value.items); }).catch(() => { if (live) setFound([]); });
    return () => { live = false; };
  }, []);
  useEffect(() => {
    if (!query.trim()) { setResults([]); return; }
    const timer = window.setTimeout(() => {
      localApi.aiCatalog(query).then((value) => setResults(value.items.filter((item) => item.reachable))).catch(() => setResults([]));
    }, 250);
    return () => window.clearTimeout(timer);
  }, [query]);

  async function run(work: () => Promise<unknown>, done: string) {
    setBusy(true); setError(null); setMessage(null);
    try { await work(); await onAccountsChanged(); setMessage(done); setAdding(null); }
    catch (caught) { setError(caught instanceof Error ? caught.message : "The account could not be added."); }
    finally { setBusy(false); }
  }

  async function signIn(providerKey: string) {
    setError(null); setMessage(null);
    try {
      if (providerKey === "gemini") {
        // Google returns to Vault in this tab; the wizard's unsaved choices stay in this browser.
        const started = await localApi.startGeminiOAuth(`${window.location.origin}/providers/gemini/oauth/callback`);
        window.location.assign(started.authorizationUrl);
        return;
      }
      const started = providerKey === "openai" ? await localApi.startChatGptOAuth() : await localApi.startXaiOAuth();
      window.open(started.verificationUrl, "_blank", "noopener,noreferrer");
      setMessage(`Enter code ${started.userCode} in the window that opened.`);
      const deadline = started.expiresAt * 1000;
      while (Date.now() < deadline) {
        await new Promise((resolve) => window.setTimeout(resolve, started.pollIntervalSeconds * 1000));
        const result = providerKey === "openai" ? await localApi.pollChatGptOAuth(started.authSessionId)
          : await localApi.pollXaiOAuth(started.authSessionId);
        if (result.status === "completed") { await onAccountsChanged(); setMessage("Signed in."); return; }
      }
      throw new Error("The sign-in expired. Try again.");
    } catch (caught) { setError(caught instanceof Error ? caught.message : "Sign-in failed."); }
  }

  function useServer(server: LocalServer) {
    const chat = server.models.find((item) => item.abilities.includes("chat")) ?? server.models[0];
    if (!chat) { setError(`${server.displayName} has no models yet. Download one in ${server.displayName}, then try again.`); return; }
    void run(() => localApi.aiAddAccount({ providerKey: server.kind === "openai_compatible" ? "local-server" : server.kind,
      modelKey: chat.modelKey, kind: "local", baseUrl: server.baseUrl, displayName: server.displayName }), `${server.displayName} added.`);
  }

  async function addProvider(event: FormEvent<HTMLFormElement>, provider: CatalogProvider) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    const text = (name: string) => String(data.get(name) || "").trim();
    const providerKey = provider.providerKey === "google" ? "gemini" : provider.providerKey;
    const settings: Record<string, string> = {};
    for (const name of provider.settings) settings[name] = text(name);
    await run(() => localApi.aiAddAccount({ providerKey, modelKey: text("modelKey"), apiKey: text("apiKey"),
      ...(provider.needsAddress ? { baseUrl: text("baseUrl") } : {}),
      ...(provider.settings.length ? { settings, kind: "cloud" as const } : {}) }), `${provider.name} added.`);
  }

  async function addServer(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    const text = (name: string) => String(data.get(name) || "").trim();
    const kind = data.get("where") === "custom" ? "custom" as const : "local" as const;
    const name = text("displayName") || "My server";
    const providerKey = name.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "").slice(0, 60) || "server";
    await run(async () => {
      const server = await localApi.aiDescribeServer(text("baseUrl"), kind, text("apiKey") || undefined);
      const model = server.models.find((item) => item.abilities.includes("chat")) ?? server.models[0];
      if (!model) throw new Error("The server answered but lists no models.");
      await localApi.aiAddAccount({ providerKey, modelKey: model.modelKey, kind, baseUrl: server.baseUrl,
        displayName: name, ...(text("apiKey") ? { apiKey: text("apiKey") } : {}) });
    }, `${name} added.`);
  }

  const known = new Set(accounts.map((item) => item.baseUrl).filter(Boolean));
  return (
    <div className="ai-setup-page">
      <p className="ai-setup-part">Accounts</p>
      <h3>Your accounts</h3>
      <p>The AI services Vault can use. One account can do several jobs.</p>
      <section aria-label="Already set up" className="ai-setup-list">
        {accounts.length ? accounts.map((account) => <article className="browser-voice-connection-row ai-setup-account" key={account.providerKey}>
          <span><strong>{accountLabel(account.providerKey, account.oauthConnected ? undefined : "api_key", account)}</strong><small>{statusText(account)}</small></span>
          <span className="browser-voice-inline-actions">
            <span className="browser-voice-state is-ready">Connected</span>
            {isOwner && account.access === "shared" && account.oauthConnected ? <button className="browser-voice-pill browser-voice-pill-muted" disabled={busy}
              onClick={() => void run(() => localApi.disconnectProviderOAuth(account.providerKey), "Signed out.")} type="button">Sign out</button> : null}
            {isOwner && account.access === "shared" && !(SIGN_IN_KEYS.has(account.providerKey) && account.oauthConnected) ? <button className="browser-voice-pill browser-voice-pill-muted" disabled={busy}
              onClick={() => { if (window.confirm(`Remove ${accountLabel(account.providerKey, "api_key", account)}? Jobs that use it go back to Vault's defaults.`))
                void run(() => SIGN_IN_KEYS.has(account.providerKey) ? localApi.removeVoiceProvider(account.providerKey) : localApi.aiRemoveAccount(account.providerKey), "Account removed."); }}
              type="button">Remove</button> : null}
          </span>
        </article>) : <p className="browser-voice-form-note">No accounts yet. Add one below.</p>}
      </section>
      <section aria-label="Found on this computer" className="ai-setup-list">
        <h4>Found on this computer</h4>
        {found === null ? <p className="browser-voice-form-note" role="status">Looking for Ollama and LM Studio…</p>
          : found.filter((server) => !known.has(server.baseUrl)).length === 0 ? <p className="browser-voice-form-note">No local model server found.</p>
          : found.filter((server) => !known.has(server.baseUrl)).map((server) => <article className="browser-voice-connection-row ai-setup-account" key={server.baseUrl}>
            <span><strong>{server.displayName}</strong><small>{server.models.length} models · {server.baseUrl}</small></span>
            {isOwner ? <button className="browser-voice-pill" disabled={busy} onClick={() => useServer(server)} type="button">Use</button> : null}
          </article>)}
      </section>
      {isOwner ? <section aria-label="Add another" className="ai-setup-list">
        <h4>Add another</h4>
        <div className="browser-voice-inline-actions">
          {SIGN_IN.map((item) => <button className="browser-voice-pill" key={item.providerKey} onClick={() => void signIn(item.providerKey)} type="button">{item.label} sign-in</button>)}
          <button className="browser-voice-pill" onClick={() => setAdding("server")} type="button">Local or custom server</button>
        </div>
        <label className="ai-setup-search"><span>Search providers</span><input onChange={(event) => setQuery(event.target.value)} placeholder="Anthropic, Groq, OpenRouter…" value={query} /></label>
        {results.map((item) => <article className="browser-voice-connection-row ai-setup-account" key={item.providerKey}>
          <span><strong>{item.name}</strong><small>{item.models} models</small></span>
          <button className="browser-voice-pill" onClick={() => setAdding(item)} type="button">Add</button>
        </article>)}
        {adding && adding !== "server" ? <form className="browser-voice-form" onSubmit={(event) => void addProvider(event, adding)}>
          <p className="browser-voice-form-note">{adding.name}: the key is encrypted on this Vault and never shown again.</p>
          <label><span>{adding.secretLabel}</span>{adding.secretLabel.includes("JSON")
            ? <textarea name="apiKey" required rows={4} /> : <input autoComplete="off" name="apiKey" required type="password" />}</label>
          {adding.needsAddress ? <label><span>Resource address</span><input name="baseUrl" placeholder="https://name.openai.azure.com" required /></label> : null}
          {adding.settings.map((name) => <label key={name}><span>{{ region: "Region", project: "Project ID", location: "Location" }[name] ?? name}</span><input name={name} required /></label>)}
          <label><span>Model</span><input name="modelKey" placeholder="Model or deployment name" required /></label>
          <div className="browser-voice-inline-actions"><button className="browser-voice-submit" disabled={busy} type="submit">Add account</button><button className="browser-voice-pill browser-voice-pill-muted" onClick={() => setAdding(null)} type="button">Cancel</button></div>
        </form> : null}
        {adding === "server" ? <form className="browser-voice-form" onSubmit={(event) => void addServer(event)}>
          <label><span>Name</span><input name="displayName" placeholder="Office server" required /></label>
          <label><span>Address</span><input name="baseUrl" placeholder="http://host.docker.internal:8000/v1" required /></label>
          <label><span>Where it runs</span><select defaultValue="local" name="where"><option value="local">This computer or home network</option><option value="custom">Elsewhere (https)</option></select></label>
          <label><span>Key (optional)</span><input autoComplete="off" name="apiKey" type="password" /></label>
          <div className="browser-voice-inline-actions"><button className="browser-voice-submit" disabled={busy} type="submit">Connect server</button><button className="browser-voice-pill browser-voice-pill-muted" onClick={() => setAdding(null)} type="button">Cancel</button></div>
        </form> : null}
      </section> : <p className="browser-voice-form-note">The Vault owner adds shared accounts. You can use the ones listed above.</p>}
      {message ? <div className="browser-voice-management-message" role="status">{message}</div> : null}
      {error ? <div className="browser-voice-management-error" role="alert">{error}</div> : null}
    </div>
  );
}
