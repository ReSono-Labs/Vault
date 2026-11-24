"""Provider registry and job resolver (DCI PROVIDERS, PROV-REGISTRY).

The one place that knows how to reach a provider's text API. Every text model call asks here
for its endpoint instead of copying a base-URL expression. An unknown provider is a clear
error, never a silent call to api.openai.com.
"""

from .endpoints import (
    OPENAI_API_BASE,
    SIGN_IN_PROVIDERS,
    ProviderUnavailableError,
    TextEndpoint,
    endpoint_for,
    is_text_provider,
    responses_base,
    text_endpoint,
)

__all__ = [
    "OPENAI_API_BASE",
    "SIGN_IN_PROVIDERS",
    "ProviderUnavailableError",
    "TextEndpoint",
    "endpoint_for",
    "is_text_provider",
    "responses_base",
    "text_endpoint",
]
