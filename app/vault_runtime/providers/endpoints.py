"""Text endpoints: the three sign-in adapters (OpenAI API key or ChatGPT sign-in, xAI, Gemini),
the any-llm adapter for Anthropic, Amazon Bedrock, Google Vertex and Azure OpenAI
(any_llm_adapter.py), and one OpenAI-compatible adapter for every other catalog provider and
for custom or local servers.

The sign-in rows are unchanged from the expressions they replaced. OpenAI-compatible providers
use Chat Completions at their catalog address, or at the owner's own address for a custom or
local server (vault_ai_custom_endpoints, carried on the credential as ``base_url``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

OPENAI_API_BASE = "https://api.openai.com/v1"
CHATGPT_CODEX_BASE = "https://chatgpt.com/backend-api/codex"
XAI_BASE = "https://api.x.ai/v1"
GEMINI_OPENAI_COMPAT_BASE = "https://generativelanguage.googleapis.com/v1beta/openai/"

SIGN_IN_PROVIDERS = frozenset({"openai", "xai", "gemini"})


class ProviderUnavailableError(ValueError):
    """The provider has no text adapter in this Vault; nothing was sent anywhere."""


@dataclass(frozen=True, slots=True)
class TextEndpoint:
    provider_key: str
    auth_method: str
    # None means the OpenAI SDK default (api.openai.com).
    base_url: str | None
    # "responses" or "chat_completions" for the Agents SDK path.
    model_api: str
    # Label used in usage records (openai, openai-chatgpt, xai, gemini, or the provider key).
    usage_provider: str
    # False for the OpenAI-compatible and any-llm adapters: many servers reject reasoning settings.
    sends_reasoning: bool = True
    # any-llm accounts: their non-secret settings (region, project, location) as sorted pairs.
    settings: tuple[tuple[str, str], ...] = ()

    @property
    def compatible(self) -> bool:
        return self.provider_key not in SIGN_IN_PROVIDERS

    def runner_options(self) -> dict[str, Any]:
        """Extra keyword arguments for sdk_runner.run_agent_turn (only non-default ones)."""
        options: dict[str, Any] = {}
        if self.model_api != "responses":
            options["model_api"] = self.model_api
        if not self.sends_reasoning:
            options["send_reasoning"] = False
        if self.compatible:
            options["usage_provider"] = self.usage_provider
        if self.model_api == "any_llm":
            options["provider_key"] = self.provider_key
            options["provider_settings"] = dict(self.settings)
        return options


def text_endpoint(provider_key: str, auth_method: str | None = "api_key", *,
                  base_url: str | None = None, settings: Any = None) -> TextEndpoint:
    """The Agents SDK endpoint for a provider and sign-in method. ``base_url`` is a custom or
    local server's own address; it never changes the sign-in providers' addresses."""
    method = auth_method or "api_key"
    if provider_key == "gemini":
        return TextEndpoint("gemini", method, GEMINI_OPENAI_COMPAT_BASE, "chat_completions", "gemini")
    if provider_key == "xai":
        return TextEndpoint("xai", method, XAI_BASE, "responses", "xai")
    if provider_key == "openai":
        if method == "chatgpt_oauth":
            return TextEndpoint("openai", method, CHATGPT_CODEX_BASE, "responses", "openai-chatgpt")
        return TextEndpoint("openai", method, None, "responses", "openai")
    from .any_llm_adapter import spec as any_llm_spec
    any_llm = any_llm_spec(provider_key)
    if any_llm is not None:
        if method != "api_key":
            raise ProviderUnavailableError(f"Provider {provider_key!r} has no sign-in adapter.")
        if any_llm.needs_address and not base_url:
            raise ProviderUnavailableError(f"Provider {provider_key!r} needs its server address in AI setup.")
        values = dict(settings or {})
        if any(name not in values for name in any_llm.settings):
            raise ProviderUnavailableError(f"Provider {provider_key!r} needs its account settings in AI setup.")
        return TextEndpoint(provider_key, method, base_url if any_llm.needs_address else None, "any_llm",
                            provider_key, sends_reasoning=False,
                            settings=tuple(sorted((name, str(values[name])) for name in any_llm.settings)))
    address = base_url
    if not address and provider_key not in {"same", "off"}:
        from .catalog import compat_base_url
        address = compat_base_url(provider_key)
    if address and method == "api_key":
        return TextEndpoint(provider_key, method, address, "chat_completions", provider_key,
                            sends_reasoning=False)
    raise ProviderUnavailableError(
        f"Vault has no text adapter for provider {provider_key!r}; choose a supported account in AI setup."
    )


def endpoint_for(provider_key: str, credential: Any) -> TextEndpoint:
    """The endpoint for a resolved credential (its sign-in method and any custom address)."""
    return text_endpoint(provider_key, getattr(credential, "auth_method", "api_key"),
                         base_url=getattr(credential, "base_url", None),
                         settings=getattr(credential, "settings", None))


def responses_base(provider_key: str, auth_method: str | None = "api_key") -> str:
    """Base URL for raw Responses API calls (help, web search): never None."""
    if provider_key not in {"openai", "xai"}:
        raise ProviderUnavailableError(f"Provider {provider_key!r} has no Responses API adapter.")
    return text_endpoint(provider_key, auth_method).base_url or OPENAI_API_BASE


def is_text_provider(provider_key: str, base_url: str | None = None, settings: Any = None) -> bool:
    try:
        text_endpoint(provider_key, "api_key", base_url=base_url, settings=settings)
    except ProviderUnavailableError:
        return False
    return True
