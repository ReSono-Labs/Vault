"""any-llm adapter: cloud providers that do not serve the OpenAI API at a fixed address.

Vault reaches these through any-llm (mozilla-ai/any-llm, Apache-2.0) and the Agents SDK's
AnyLLMModel. Everything else uses the sign-in adapters or the OpenAI-compatible adapter.

- anthropic: Anthropic's own Messages API (its OpenAI-compatible route drops prompt caching)
- amazon-bedrock: a Bedrock API key and the account's region
- google-vertex: a Google Cloud service account key, project and location
- azure: an Azure OpenAI resource address and key
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any, Mapping


@dataclass(frozen=True, slots=True)
class AnyLLMSpec:
    any_llm_name: str
    # "api_key" or "service_account" (a Google service account key in JSON).
    secret: str
    settings: tuple[str, ...] = ()
    needs_address: bool = False
    secret_label: str = "API key"


SPECS: dict[str, AnyLLMSpec] = {
    "anthropic": AnyLLMSpec("anthropic", "api_key"),
    "amazon-bedrock": AnyLLMSpec("bedrock", "api_key", ("region",), secret_label="Bedrock API key"),
    "google-vertex": AnyLLMSpec("vertexai", "service_account", ("project", "location"),
                                secret_label="Service account key (JSON)"),
    "azure": AnyLLMSpec("azureopenai", "api_key", needs_address=True),
}

_SETTING_RULES = {
    "region": re.compile(r"[a-z]{2}(-gov)?-[a-z]+-\d"),
    "project": re.compile(r"[a-z][a-z0-9-]{4,28}[a-z0-9]"),
    "location": re.compile(r"global|[a-z]+-[a-z]+\d+"),
}
_AZURE_HOSTS = (".openai.azure.com", ".cognitiveservices.azure.com", ".services.ai.azure.com")


def spec(provider_key: str) -> AnyLLMSpec | None:
    return SPECS.get(provider_key)


def validate_settings(provider_key: str, settings: Mapping[str, Any] | None) -> dict[str, str]:
    """Only the settings this provider uses, each checked against its rule."""
    item = SPECS[provider_key]
    given = dict(settings or {})
    unknown = set(given) - set(item.settings)
    if unknown:
        raise ValueError(f"Unknown setting: {sorted(unknown)[0]}")
    result: dict[str, str] = {}
    for name in item.settings:
        value = given.get(name)
        if not isinstance(value, str) or not _SETTING_RULES[name].fullmatch(value):
            raise ValueError(f"{name} is invalid")
        result[name] = value
    return result


def validate_address(provider_key: str, url: str | None) -> str | None:
    item = SPECS[provider_key]
    if not item.needs_address:
        if url:
            raise ValueError("This provider does not take a server address.")
        return None
    from urllib.parse import urlsplit
    parsed = urlsplit(str(url or ""))
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host.endswith(_AZURE_HOSTS) or parsed.username or parsed.password \
            or parsed.query or parsed.fragment:
        raise ValueError("Use your Azure OpenAI resource address, for example https://name.openai.azure.com")
    return f"https://{host}"


def validate_secret(provider_key: str, secret: str) -> str:
    """The value to encrypt: an API key without spaces, or a compact service account JSON."""
    item = SPECS[provider_key]
    if item.secret == "api_key":
        if not secret or len(secret) > 4096 or any(character.isspace() for character in secret):
            raise ValueError("apiKey is malformed")
        return secret
    try:
        value = json.loads(secret)
    except (TypeError, ValueError) as exc:
        raise ValueError("The service account key must be the JSON file Google gave you.") from exc
    if not isinstance(value, dict) or value.get("type") != "service_account" \
            or not isinstance(value.get("client_email"), str) or not isinstance(value.get("private_key"), str):
        raise ValueError("The service account key must be the JSON file Google gave you.")
    compact = json.dumps(value, separators=(",", ":"), sort_keys=True)
    if len(compact) > 16_384:
        raise ValueError("The service account key is too large.")
    return compact


def create_kwargs(provider_key: str, secret: str, settings: Mapping[str, Any] | None) -> tuple[str | None, dict[str, Any]]:
    """(api_key, extra AnyLLM.create arguments) for one account. Credentials are always explicit,
    so ambient AWS, Azure or Google settings in the container are never used."""
    item = SPECS[provider_key]
    values = dict(settings or {})
    if item.any_llm_name == "bedrock":
        return secret, {"region_name": values["region"]}
    if item.any_llm_name == "vertexai":
        from google.oauth2 import service_account
        credentials = service_account.Credentials.from_service_account_info(
            json.loads(secret), scopes=["https://www.googleapis.com/auth/cloud-platform"])
        return None, {"project": values["project"], "location": values["location"], "credentials": credentials}
    return secret, {}


def build_model(provider_key: str, model: str, secret: str, base_url: str | None,
                settings: Mapping[str, Any] | None):
    """An Agents SDK model for this account."""
    from agents.extensions.models.any_llm_model import AnyLLMModel
    from any_llm import AnyLLM

    item = SPECS[provider_key]
    api_key, extra = create_kwargs(provider_key, secret, settings)

    class VaultAnyLLMModel(AnyLLMModel):
        # AnyLLMModel passes only api_key and api_base to AnyLLM.create; Bedrock and Vertex need
        # their region, project and credentials too. Fill the SDK's provider cache (0.18.3) first.
        def _get_provider(self):
            if self._provider_cache.get(False) is None:
                self._provider_cache[False] = AnyLLM.create(
                    self._provider_name, api_key=api_key, api_base=base_url, **extra)
            return super()._get_provider()

    return VaultAnyLLMModel(f"{item.any_llm_name}/{model}", base_url=base_url, api_key=api_key)


def complete(provider_key: str, model: str, secret: str, base_url: str | None,
             settings: Mapping[str, Any] | None, messages: list[dict[str, str]]) -> dict[str, Any]:
    """One plain chat completion (help answers); returns the OpenAI-shaped JSON."""
    from any_llm import AnyLLM

    item = SPECS[provider_key]
    api_key, extra = create_kwargs(provider_key, secret, settings)
    client = AnyLLM.create(item.any_llm_name, api_key=api_key, api_base=base_url, **extra)
    response = client.completion(model=model, messages=messages)
    return response.model_dump() if hasattr(response, "model_dump") else dict(response)
