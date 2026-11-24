"""AI jobs (PROVIDERS design 2026-11-23, wizard 2026-11-24).

Each kind of work Vault does is a job; each job uses one account and one model. Which calls
belong to which job:

- assistant: chat, Link chat, the coordinator and its wake turns
- background: background runs (specialists, routines), memory and Decisions reviews, chat
  titles, in-app help, generated cards, the Link phone call's helper agent
- voice: browser voice and Link phone calls
- web_search: the web_search tool
- routing: faster tool choice (Decisions) and card layout hints
- transcription: live transcription in voice calls
- embeddings: memory search
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

JOBS = ("assistant", "background", "voice", "web_search", "routing", "transcription", "embeddings")


class JobOffError(RuntimeError):
    """The owner turned this optional job off in AI setup."""


@dataclass(frozen=True, slots=True)
class JobAccess:
    job: str
    provider_key: str
    credential: Any
    model: str
    # False while the job follows today's single provider selection.
    assigned: bool

    @property
    def auth_method(self) -> str:
        return str(getattr(self.credential, "auth_method", "api_key") or "api_key")

    def endpoint(self):
        from .endpoints import text_endpoint
        return text_endpoint(self.provider_key, self.auth_method)


def job_selection(credentials: Any, *, user_id: str, workspace_id: str, job: str,
                  capability: str | None = None) -> tuple[str, Any, str]:
    """(provider_key, credential, model) for a job. Every call site and every model-identity check
    uses this, so a review's recorded provider and model match the ones it ran on. Credential stores
    without job support (bound review access, test doubles) keep the selected provider and its
    background model."""
    if callable(getattr(type(credentials), "job_access", None)):
        access = credentials.job_access(user_id=user_id, workspace_id=workspace_id, job=job,
                                        capability=capability)
        return access.provider_key, access.credential, access.model
    selector = getattr(credentials, "selected_provider", None)
    provider = selector(user_id=user_id, workspace_id=workspace_id) if selector else "openai"
    options: dict[str, Any] = {"user_id": user_id, "workspace_id": workspace_id}
    if selector:
        options["provider_key"] = provider
    if capability is not None:
        options["capability"] = capability
    try:
        credential, model = credentials.background_access(**options)
    except TypeError:
        options.pop("capability", None)
        credential, model = credentials.background_access(**options)
    return provider, credential, model
