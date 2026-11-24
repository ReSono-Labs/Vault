"""Token usage for every model call (CACHE-USAGE).

One row per model response: who it was for, which provider and model, what it was for, and
the input, cached, cache-write, output and reasoning token counts the provider reported.
A count the provider did not report is stored as NULL, never as zero. Recording never
raises into the caller: a model call does not fail because its usage could not be saved.
No prompt or answer text is stored.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Iterator, Mapping

_LOG = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class UsageScope:
    user_id: str
    workspace_id: str
    purpose: str | None = None


@dataclass(frozen=True, slots=True)
class TokenCounts:
    input_tokens: int | None = None
    cached_tokens: int | None = None
    cache_write_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None

    @property
    def empty(self) -> bool:
        return all(value is None for value in (
            self.input_tokens, self.cached_tokens, self.cache_write_tokens,
            self.output_tokens, self.reasoning_tokens))


_SCOPE: ContextVar[UsageScope | None] = ContextVar("vault_model_usage_scope", default=None)
_RECORDER: "UsageRecorder | None" = None


@contextmanager
def usage_scope(user_id: str | None, workspace_id: str | None, purpose: str | None = None) -> Iterator[None]:
    """Attribute model calls made inside this block (same thread or tasks/threads it starts
    with copied context, such as asyncio.run and asyncio.to_thread) to this user and workspace.
    Without both ids nothing is attributed (and nothing is recorded); the call is unaffected."""
    if not user_id or not workspace_id:
        yield
        return
    token = _SCOPE.set(UsageScope(str(user_id), str(workspace_id), purpose))
    try:
        yield
    finally:
        _SCOPE.reset(token)


def scope_for(principal: Any, purpose: str | None = None):
    """usage_scope for an object with user_id and workspace_id (missing ids: no attribution)."""
    return usage_scope(getattr(principal, "user_id", None), getattr(principal, "workspace_id", None), purpose)


def current_scope() -> UsageScope | None:
    return _SCOPE.get()


def configure(recorder: "UsageRecorder | None") -> None:
    global _RECORDER
    _RECORDER = recorder


def provider_for_base_url(base_url: str | None) -> str:
    """Provider label for the shared runner's base URL (None is the OpenAI API)."""
    url = (base_url or "").lower()
    if not url:
        return "openai"
    if "chatgpt.com" in url:
        return "openai-chatgpt"
    if "x.ai" in url:
        return "xai"
    if "generativelanguage.googleapis.com" in url:
        return "gemini"
    return "other"


def record(provider: str, model: str | None, purpose: str, counts: TokenCounts, *,
           scope: UsageScope | None = None) -> None:
    """Save one usage row. Without a scope (no user known) or recorder, nothing is saved."""
    recorder = _RECORDER
    scope = scope or _SCOPE.get()
    if recorder is None or scope is None or not scope.user_id or not scope.workspace_id:
        return
    try:
        recorder.write(scope, provider=provider, model=model or None,
                       purpose=(scope.purpose or purpose or "unknown"), counts=counts)
    except Exception:
        _LOG.warning("model_usage_record_failed provider=%s purpose=%s", provider, purpose)


# ---- Normalizers: one per provider usage shape --------------------------------------------

def _int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and value.is_integer() and value >= 0:
        return int(value)
    return None


def _get(value: Any, name: str) -> Any:
    if isinstance(value, Mapping):
        return value.get(name)
    return getattr(value, name, None)


def from_sdk_usage(usage: Any) -> TokenCounts:
    """Agents SDK ``Usage`` (one ModelResponse). The SDK reports 0 where a provider sent
    nothing, so zero details are kept as reported; a response with no tokens at all is empty."""
    if usage is None:
        return TokenCounts()
    input_details = _get(usage, "input_tokens_details")
    output_details = _get(usage, "output_tokens_details")
    counts = TokenCounts(
        input_tokens=_int(_get(usage, "input_tokens")),
        cached_tokens=_int(_get(input_details, "cached_tokens")),
        cache_write_tokens=_int(_get(input_details, "cache_write_tokens")),
        output_tokens=_int(_get(usage, "output_tokens")),
        reasoning_tokens=_int(_get(output_details, "reasoning_tokens")),
    )
    if not counts.input_tokens and not counts.output_tokens:
        return TokenCounts()  # The provider returned no usage for this response.
    return counts


def from_responses_json(payload: Any) -> TokenCounts:
    """OpenAI or xAI Responses JSON (``usage`` with input_tokens_details). xAI also reports
    ``cached_tokens`` / ``prompt_tokens_details`` on Chat Completions shapes."""
    usage = _get(payload, "usage") if isinstance(payload, Mapping) else None
    if not isinstance(usage, Mapping):
        return TokenCounts()
    input_details = usage.get("input_tokens_details") or usage.get("prompt_tokens_details") or {}
    output_details = usage.get("output_tokens_details") or usage.get("completion_tokens_details") or {}
    return TokenCounts(
        input_tokens=_int(usage.get("input_tokens", usage.get("prompt_tokens"))),
        cached_tokens=_int(_get(input_details, "cached_tokens") if input_details else usage.get("cached_tokens")),
        cache_write_tokens=_int(_get(input_details, "cache_write_tokens")) if input_details else None,
        output_tokens=_int(usage.get("output_tokens", usage.get("completion_tokens"))),
        reasoning_tokens=_int(_get(output_details, "reasoning_tokens")) if output_details else None,
    )


def from_gemini_json(payload: Any) -> TokenCounts:
    """Gemini generateContent / Live ``usageMetadata``."""
    usage = _get(payload, "usageMetadata") if isinstance(payload, Mapping) else None
    if not isinstance(usage, Mapping):
        return TokenCounts()
    return TokenCounts(
        input_tokens=_int(usage.get("promptTokenCount")),
        cached_tokens=_int(usage.get("cachedContentTokenCount")),
        output_tokens=_int(usage.get("candidatesTokenCount", usage.get("responseTokenCount"))),
        reasoning_tokens=_int(usage.get("thoughtsTokenCount")),
    )


def from_realtime_event(payload: Any) -> TokenCounts:
    """Realtime ``response.done`` (OpenAI and xAI): response.usage with input_token_details;
    also accepts a top-level ``usage`` and Gemini Live ``usageMetadata``."""
    if not isinstance(payload, Mapping):
        return TokenCounts()
    gemini = from_gemini_json(payload)
    if not gemini.empty:
        return gemini
    response = payload.get("response")
    usage = response.get("usage") if isinstance(response, Mapping) else payload.get("usage")
    if not isinstance(usage, Mapping):
        return TokenCounts()
    details = usage.get("input_token_details") or usage.get("input_tokens_details") or {}
    output_details = usage.get("output_token_details") or usage.get("output_tokens_details") or {}
    return TokenCounts(
        input_tokens=_int(usage.get("input_tokens")),
        cached_tokens=_int(_get(details, "cached_tokens")) if details else None,
        cache_write_tokens=_int(_get(details, "cache_write_tokens")) if details else None,
        output_tokens=_int(usage.get("output_tokens")),
        reasoning_tokens=_int(_get(output_details, "reasoning_tokens")) if output_details else None,
    )


class UsageRecorder:
    """Writes usage rows to vault_private.vault_model_usage (migration 0006)."""

    def __init__(self, *, database_url: str, watch: Any = None) -> None:
        self._database_url = database_url
        # CACHE-NOTICE: told about every saved row (providers/cache/watch.py).
        self.watch = watch

    def _connect(self):
        import psycopg
        return psycopg.connect(self._database_url, connect_timeout=5, autocommit=True)

    def write(self, scope: UsageScope, *, provider: str, model: str | None, purpose: str,
              counts: TokenCounts) -> None:
        if counts.empty:
            return
        with self._connect() as connection:
            connection.execute(
                """INSERT INTO vault_private.vault_model_usage
                   (user_id, workspace_id, provider, model, purpose, input_tokens, cached_tokens,
                    cache_write_tokens, output_tokens, reasoning_tokens)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (scope.user_id, scope.workspace_id, provider[:64], (model or "")[:128] or None,
                 purpose[:96], counts.input_tokens, counts.cached_tokens, counts.cache_write_tokens,
                 counts.output_tokens, counts.reasoning_tokens),
            )
        if self.watch is not None:
            self.watch.observe(scope, provider=provider, model=model, purpose=purpose, counts=counts)

    def write_voice(self, *, user_id: str, workspace_id: str, voice_session_id: str,
                    counts: TokenCounts) -> None:
        """Voice usage takes its provider and model from the voice session row."""
        if counts.empty:
            return
        with self._connect() as connection:
            row = connection.execute(
                """SELECT provider_key, model_key FROM vault_private.vault_voice_sessions
                   WHERE voice_session_id=%s AND user_id=%s AND workspace_id=%s""",
                (voice_session_id, user_id, workspace_id),
            ).fetchone()
        provider, model = (str(row[0]), str(row[1])) if row else ("voice", None)
        self.write(UsageScope(user_id, workspace_id), provider=provider, model=model,
                   purpose="voice", counts=counts)


def cache_rejected(spec: Any, provider: str, model: str) -> None:
    """The provider refused a cache adapter's hint: tell the owner once (CACHE-NOTICE)."""
    recorder, scope = _RECORDER, _SCOPE.get()
    watch = getattr(recorder, "watch", None)
    if watch is not None and scope is not None:
        watch.rejected(scope, spec, provider, model)


def record_voice_event(*, user_id: str, workspace_id: str, voice_session_id: str, payload: Any) -> None:
    recorder = _RECORDER
    if recorder is None:
        return
    counts = from_realtime_event(payload)
    if counts.empty:
        return
    try:
        recorder.write_voice(user_id=user_id, workspace_id=workspace_id,
                             voice_session_id=voice_session_id, counts=counts)
    except Exception:
        _LOG.warning("model_usage_voice_record_failed")
