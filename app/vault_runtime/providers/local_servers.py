"""Find local model servers and read what their models can do (PROV-CHECKS, first guess).

- Ollama: /api/tags lists models, /api/show gives each model's capabilities
  (completion, tools, vision, thinking, embedding).
- LM Studio: /api/v0/models gives each model's type (llm, vlm, embeddings) and max context.
- Any other OpenAI-compatible server: only names from /v1/models.

The list is a first guess for the wizard; the job checks decide. Vault runs in Docker, so the
host's servers are reached at host.docker.internal; the same ports on 127.0.0.1 are tried too.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx

DEFAULT_CANDIDATES = (
    ("ollama", "Ollama", "http://host.docker.internal:11434/v1"),
    ("ollama", "Ollama", "http://127.0.0.1:11434/v1"),
    ("lmstudio", "LM Studio", "http://host.docker.internal:1234/v1"),
    ("lmstudio", "LM Studio", "http://127.0.0.1:1234/v1"),
)
PROBE_SECONDS = 2.0
# Vault's own private embedding runtime (local_embeddings.packaged_runtime); never offered.
_PRIVATE_PORTS = {11435}


@dataclass(frozen=True, slots=True)
class LocalModel:
    model_key: str
    abilities: tuple[str, ...] = ()       # chat, tools, vision, thinking, embeddings
    context_limit: int | None = None

    def summary(self) -> dict[str, object]:
        return {"modelKey": self.model_key, "abilities": list(self.abilities), "contextLimit": self.context_limit}


@dataclass(frozen=True, slots=True)
class LocalServer:
    kind: str                 # ollama, lmstudio, openai_compatible
    display_name: str
    base_url: str             # the OpenAI-compatible address Vault calls (…/v1)
    models: tuple[LocalModel, ...] = field(default_factory=tuple)

    def summary(self) -> dict[str, object]:
        return {"kind": self.kind, "displayName": self.display_name, "baseUrl": self.base_url,
                "models": [model.summary() for model in self.models]}


def _root(base_url: str) -> str:
    value = base_url.rstrip("/")
    return value[:-3] if value.endswith("/v1") else value


def _get(client: httpx.Client, url: str) -> Any:
    response = client.get(url, timeout=PROBE_SECONDS)
    response.raise_for_status()
    return response.json()


def _ollama(client: httpx.Client, base_url: str) -> LocalServer | None:
    root = _root(base_url)
    try:
        tags = _get(client, f"{root}/api/tags")
    except Exception:
        return None
    models = []
    for item in (tags.get("models") or [])[:200] if isinstance(tags, dict) else []:
        name = item.get("name") if isinstance(item, dict) else None
        if not isinstance(name, str):
            continue
        abilities: list[str] = []
        context = None
        try:
            shown = client.post(f"{root}/api/show", json={"model": name}, timeout=PROBE_SECONDS).json()
            mapping = {"completion": "chat", "tools": "tools", "vision": "vision", "thinking": "thinking",
                       "embedding": "embeddings"}
            abilities = [mapping[c] for c in shown.get("capabilities") or [] if c in mapping]
            info = shown.get("model_info") or {}
            context = next((int(v) for k, v in info.items() if k.endswith(".context_length") and isinstance(v, int)), None)
        except Exception:
            pass
        models.append(LocalModel(name, tuple(abilities), context))
    return LocalServer("ollama", "Ollama", f"{root}/v1", tuple(models))


def _lmstudio(client: httpx.Client, base_url: str) -> LocalServer | None:
    root = _root(base_url)
    try:
        listed = _get(client, f"{root}/api/v0/models")
    except Exception:
        return None
    models = []
    for item in (listed.get("data") or [])[:200] if isinstance(listed, dict) else []:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        kind = item.get("type")
        abilities = {"llm": ("chat",), "vlm": ("chat", "vision"), "embeddings": ("embeddings",)}.get(kind, ())
        if "tool_use" in (item.get("capabilities") or []):
            abilities = abilities + ("tools",)
        context = item.get("max_context_length")
        models.append(LocalModel(item["id"], abilities, int(context) if isinstance(context, int) else None))
    return LocalServer("lmstudio", "LM Studio", f"{root}/v1", tuple(models))


def _openai_compatible(client: httpx.Client, base_url: str, api_key: str | None) -> LocalServer | None:
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        response = client.get(f"{base_url.rstrip('/')}/models", headers=headers, timeout=PROBE_SECONDS)
        response.raise_for_status()
        listed = response.json()
    except Exception:
        return None
    names = [item["id"] for item in (listed.get("data") or [])[:500]
             if isinstance(item, dict) and isinstance(item.get("id"), str)] if isinstance(listed, dict) else []
    return LocalServer("openai_compatible", urlsplit(base_url).hostname or "Server", base_url.rstrip("/"),
                       tuple(LocalModel(name) for name in names))


def describe(base_url: str, *, api_key: str | None = None, kind: str | None = None,
             client_factory: Callable[[], httpx.Client] | None = None) -> LocalServer | None:
    """What one server offers, or None when it cannot be reached. ``base_url`` must already be
    validated by the credential store's address rules."""
    port = urlsplit(base_url).port
    if port in _PRIVATE_PORTS:
        return None
    with (client_factory or _client)() as client:
        if kind in {None, "ollama"}:
            found = _ollama(client, base_url)
            if found is not None:
                return found
        if kind in {None, "lmstudio"}:
            found = _lmstudio(client, base_url)
            if found is not None:
                return found
        return _openai_compatible(client, base_url, api_key)


def discover(*, client_factory: Callable[[], httpx.Client] | None = None) -> list[LocalServer]:
    """Ollama and LM Studio at their usual addresses; one entry per kind."""
    found: dict[str, LocalServer] = {}
    for kind, _name, url in DEFAULT_CANDIDATES:
        if kind in found:
            continue
        server = describe(url, kind=kind, client_factory=client_factory)
        if server is not None and server.kind == kind:
            found[kind] = server
    return list(found.values())


def _client() -> httpx.Client:
    # No redirects: a local server answering with a redirect elsewhere is not followed.
    return httpx.Client(follow_redirects=False, trust_env=False)


def model_list(provider_key: str, credential: Any) -> list[dict[str, object]]:
    """Models to offer for an account: a local or custom server's own list, else the catalog."""
    base_url = getattr(credential, "base_url", None)
    if base_url:
        server = describe(base_url, api_key=getattr(credential, "value", None))
        return [model.summary() | {"source": server.kind} for model in server.models] if server else []
    from .catalog import models
    return [item.summary() | {"source": "catalog"} for item in models(provider_key)]


