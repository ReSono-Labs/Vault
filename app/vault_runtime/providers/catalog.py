"""Provider and model catalog: a trimmed snapshot of https://models.dev/api.json (MIT, sst/models.dev).

Read-only and offline. Vault never fetches the live catalog at runtime; a maintainer refreshes the
snapshot with ``python -m app.vault_runtime.providers.catalog refresh <api.json>``. The catalog is a
first guess for the wizard (names, limits, tool and structured-output support); the job checks
(PROV-CHECKS) decide whether a model really works.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import gzip
import json
from pathlib import Path
import sys
from typing import Any

SNAPSHOT = Path(__file__).with_name("models-dev.json.gz")

_PROVIDER_FIELDS = ("api", "doc", "env", "name", "npm")
_MODEL_FIELDS = ("attachment", "cost", "family", "limit", "modalities", "name", "open_weights",
                 "reasoning", "release_date", "structured_output", "tool_call")
# Base prices per million tokens; tiered and long-context prices are dropped.
_COST_FIELDS = ("cache_read", "cache_write", "input", "output")

# Providers the catalog lists only with their own SDK package (no ``api`` URL) that also serve the
# OpenAI Chat Completions API at a fixed address (each provider's OpenAI-compatibility docs).
# Anthropic, Bedrock, Vertex and Azure use the any-llm adapter instead (any_llm_adapter.py);
# other gateways are added as a custom endpoint with their own address.
COMPAT_BASES = {
    "cerebras": "https://api.cerebras.ai/v1",
    "cohere": "https://api.cohere.ai/compatibility/v1",
    "deepinfra": "https://api.deepinfra.com/v1/openai",
    "groq": "https://api.groq.com/openai/v1",
    "mistral": "https://api.mistral.ai/v1",
    "perplexity": "https://api.perplexity.ai",
    "togetherai": "https://api.together.xyz/v1",
    "venice": "https://api.venice.ai/api/v1",
}

# Vault's own sign-in adapters; the catalog only supplies their model lists.
SIGN_IN_PROVIDERS = {"openai": "openai", "xai": "xai", "gemini": "google"}


@dataclass(frozen=True, slots=True)
class CatalogModel:
    provider_key: str
    model_id: str
    name: str
    tool_call: bool
    structured_output: bool | None
    reasoning: bool
    input_modalities: tuple[str, ...]
    output_modalities: tuple[str, ...]
    context_limit: int | None
    output_limit: int | None
    cost_input: float | None
    cost_output: float | None
    cost_cache_read: float | None
    open_weights: bool
    release_date: str | None

    def summary(self) -> dict[str, object]:
        return {
            "providerKey": self.provider_key, "modelKey": self.model_id, "name": self.name,
            "toolCall": self.tool_call, "structuredOutput": self.structured_output,
            "reasoning": self.reasoning, "input": list(self.input_modalities),
            "output": list(self.output_modalities), "contextLimit": self.context_limit,
            "outputLimit": self.output_limit, "costInput": self.cost_input,
            "costOutput": self.cost_output, "costCacheRead": self.cost_cache_read,
            "openWeights": self.open_weights, "releaseDate": self.release_date,
        }


@dataclass(frozen=True, slots=True)
class CatalogProvider:
    provider_key: str
    name: str
    base_url: str | None
    doc: str | None
    env: tuple[str, ...]
    model_count: int

    @property
    def adapter(self) -> str | None:
        """Which Vault adapter reaches it: sign_in, any_llm, openai_compatible, or None."""
        from .any_llm_adapter import SPECS
        if self.provider_key in SIGN_IN_PROVIDERS.values():
            return "sign_in"
        if self.provider_key in SPECS:
            return "any_llm"
        return "openai_compatible" if self.base_url else None

    @property
    def reachable(self) -> bool:
        return self.adapter is not None

    def summary(self) -> dict[str, object]:
        from .any_llm_adapter import SPECS
        any_llm = SPECS.get(self.provider_key)
        return {"providerKey": self.provider_key, "name": self.name, "baseUrl": self.base_url,
                "doc": self.doc, "models": self.model_count, "reachable": self.reachable,
                "adapter": self.adapter,
                "settings": list(any_llm.settings) if any_llm else [],
                "needsAddress": bool(any_llm and any_llm.needs_address),
                "secretLabel": any_llm.secret_label if any_llm else "API key"}


@lru_cache(maxsize=1)
def _data() -> dict[str, Any]:
    with gzip.open(SNAPSHOT, "rt", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict) or not isinstance(data.get("providers"), dict):
        raise RuntimeError("The provider catalog snapshot is malformed.")
    return data


def fetched() -> str:
    return str(_data().get("fetched") or "")


def _catalog_key(provider_key: str) -> str:
    return SIGN_IN_PROVIDERS.get(provider_key, provider_key)


def provider(provider_key: str) -> CatalogProvider | None:
    key = _catalog_key(provider_key)
    raw = _data()["providers"].get(key)
    if not isinstance(raw, dict):
        return None
    api = raw.get("api") if isinstance(raw.get("api"), str) else None
    return CatalogProvider(
        provider_key=key, name=str(raw.get("name") or key),
        base_url=api or COMPAT_BASES.get(key), doc=raw.get("doc") if isinstance(raw.get("doc"), str) else None,
        env=tuple(str(item) for item in raw.get("env") or ()), model_count=len(raw.get("models") or {}),
    )


def compat_base_url(provider_key: str) -> str | None:
    """The OpenAI-compatible address for a catalog provider, or None."""
    if provider_key in SIGN_IN_PROVIDERS:
        return None
    entry = provider(provider_key)
    return entry.base_url if entry else None


def providers() -> tuple[CatalogProvider, ...]:
    items = (provider(key) for key in sorted(_data()["providers"]))
    return tuple(item for item in items if item is not None)


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _limit(value: Any) -> int | None:
    return int(value) if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _model(provider_key: str, model_id: str, raw: dict[str, Any]) -> CatalogModel:
    modalities = raw.get("modalities") if isinstance(raw.get("modalities"), dict) else {}
    limit = raw.get("limit") if isinstance(raw.get("limit"), dict) else {}
    cost = raw.get("cost") if isinstance(raw.get("cost"), dict) else {}
    structured = raw.get("structured_output")
    return CatalogModel(
        provider_key=provider_key, model_id=model_id, name=str(raw.get("name") or model_id),
        tool_call=bool(raw.get("tool_call")),
        structured_output=structured if isinstance(structured, bool) else None,
        reasoning=bool(raw.get("reasoning")),
        input_modalities=tuple(str(item) for item in modalities.get("input") or ()),
        output_modalities=tuple(str(item) for item in modalities.get("output") or ()),
        context_limit=_limit(limit.get("context")), output_limit=_limit(limit.get("output")),
        cost_input=_number(cost.get("input")), cost_output=_number(cost.get("output")),
        cost_cache_read=_number(cost.get("cache_read")), open_weights=bool(raw.get("open_weights")),
        release_date=raw.get("release_date") if isinstance(raw.get("release_date"), str) else None,
    )


def models(provider_key: str) -> tuple[CatalogModel, ...]:
    key = _catalog_key(provider_key)
    raw = _data()["providers"].get(key)
    if not isinstance(raw, dict):
        return ()
    items = raw.get("models") or {}
    return tuple(_model(key, model_id, items[model_id]) for model_id in sorted(items)
                 if isinstance(items[model_id], dict))


def model(provider_key: str, model_id: str) -> CatalogModel | None:
    key = _catalog_key(provider_key)
    raw = _data()["providers"].get(key)
    entry = (raw.get("models") or {}).get(model_id) if isinstance(raw, dict) else None
    return _model(key, model_id, entry) if isinstance(entry, dict) else None


def search(query: str, *, limit: int = 20) -> tuple[CatalogProvider, ...]:
    """Providers whose key or name contains every word of the query; exact and prefix matches first."""
    words = [word for word in str(query or "").lower().split() if word][:6]
    if not words:
        return ()
    found = []
    for item in providers():
        text = f"{item.provider_key} {item.name}".lower()
        if all(word in text for word in words):
            joined = " ".join(words)
            rank = 0 if item.provider_key == joined or item.name.lower() == joined else (
                1 if item.provider_key.startswith(words[0]) or item.name.lower().startswith(words[0]) else 2)
            found.append((rank, item.name.lower(), item))
    found.sort(key=lambda entry: (entry[0], entry[1]))
    return tuple(entry[2] for entry in found[:max(1, min(limit, 100))])


def trim(raw: dict[str, Any], *, fetched_on: str) -> dict[str, Any]:
    """Keep only the fields Vault reads (the raw file is about twice the size)."""
    providers_out: dict[str, Any] = {}
    for key, entry in sorted(raw.items()):
        if not isinstance(entry, dict):
            continue
        item = {name: entry[name] for name in _PROVIDER_FIELDS if name in entry}
        item["models"] = {
            model_id: _trim_model(spec)
            for model_id, spec in sorted((entry.get("models") or {}).items()) if isinstance(spec, dict)
        }
        providers_out[key] = item
    return {"fetched": fetched_on, "providers": providers_out, "source": "https://models.dev/api.json"}


def _trim_model(spec: dict[str, Any]) -> dict[str, Any]:
    kept = {name: spec[name] for name in _MODEL_FIELDS if name in spec}
    if isinstance(kept.get("cost"), dict):
        kept["cost"] = {name: kept["cost"][name] for name in _COST_FIELDS if name in kept["cost"]}
    return kept


def _refresh(source: str, fetched_on: str | None = None) -> None:
    from datetime import date
    raw = json.loads(Path(source).read_text(encoding="utf-8"))
    trimmed = trim(raw, fetched_on=fetched_on or date.today().isoformat())
    body = json.dumps(trimmed, separators=(",", ":"), sort_keys=True).encode("utf-8")
    with open(SNAPSHOT, "wb") as raw_file, gzip.GzipFile(fileobj=raw_file, mode="wb", compresslevel=9, mtime=0) as handle:
        handle.write(body)  # mtime=0: the same input gives the same file.
    print(f"{len(trimmed['providers'])} providers written to {SNAPSHOT}")


if __name__ == "__main__":
    if len(sys.argv) not in {3, 4} or sys.argv[1] != "refresh":
        raise SystemExit("usage: python -m app.vault_runtime.providers.catalog refresh <api.json> [fetched-date]")
    _refresh(sys.argv[2], sys.argv[3] if len(sys.argv) == 4 else None)
