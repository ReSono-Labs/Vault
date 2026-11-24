"""Cache notices (DCI CACHE-NOTICE).

Watches every recorded model call. The owner and their coordinator are told once when:
- the provider and model in use have no cache adapter ("No caching set up"), or
- the active adapter stops producing cache hits: 20 calls in a row over 1,024 input tokens with
  zero cached tokens ("Caching stopped working"), or the provider refused the adapter's hint.

Once per state: the notice is a vault_background_events row with a unique key (kind
``cache_notice``); a repeat insert does nothing. The notice reaches the owner as a UI
notification, and the coordinator reads it in its next reply (it never starts a turn of its own,
which would spend more of the owner's usage).
"""

from __future__ import annotations

import logging
import threading
from typing import Any
from uuid import uuid4

from . import spec_for

LOGGER = logging.getLogger(__name__)
STALE_THRESHOLD = 20          # owner decision pending; the proposed default (CACHE-NOTICE)
MIN_INPUT_TOKENS = 1024
_SKIP_PURPOSES = {"check", "cache_adapter_test", "decisions", "decisions_shared"}   # tiny or uncacheable by design
_MODEL_API = {"openai": "responses", "openai-chatgpt": "responses", "xai": "responses", "gemini": "chat_completions",
              "anthropic": "any_llm", "amazon-bedrock": "any_llm", "google-vertex": "any_llm", "azure": "any_llm"}


def model_api_for(provider: str) -> str:
    return _MODEL_API.get(provider, "chat_completions")


class CacheWatch:
    def __init__(self, *, database_url: str, notify: Any = None) -> None:
        self._database_url = database_url
        self._notify = notify
        self._misses: dict[tuple[str, str, str, str], int] = {}
        self._lock = threading.Lock()

    def _connect(self):
        import psycopg
        return psycopg.connect(self._database_url, connect_timeout=5, autocommit=True)

    def observe(self, scope: Any, *, provider: str, model: str | None, purpose: str, counts: Any) -> None:
        """Called after each usage row; never raises into the model call."""
        try:
            self._observe(scope, provider, model or "", purpose, counts)
        except Exception:
            LOGGER.warning("cache_watch_failed provider=%s", provider)

    def _observe(self, scope, provider, model, purpose, counts) -> None:
        if purpose in _SKIP_PURPOSES or provider in {"other", ""} or not model:
            return
        tokens = counts.input_tokens or 0
        if tokens < MIN_INPUT_TOKENS:
            return
        spec = spec_for(provider, None, model_api_for(provider), model,
                        user_id=scope.user_id, workspace_id=scope.workspace_id)
        if spec is None:
            self._notice(scope, f"none:{provider}:{model}", {
                "state": "no_adapter", "provider": provider, "model": model,
                "title": "No caching set up for this model",
                "body": (f"Vault has no prompt cache adapter for {provider} {model}, so repeated instructions are sent "
                         "and billed in full every time. Ask your assistant to set one up, or pick a model that has one in AI setup.")})
            return
        if counts.cached_tokens is None:
            return   # The provider does not report cache use: nothing to judge.
        key = (scope.user_id, scope.workspace_id, spec.id, model)
        with self._lock:
            misses = 0 if counts.cached_tokens > 0 else self._misses.get(key, 0) + 1
            self._misses[key] = misses
        if misses == STALE_THRESHOLD:
            self._notice(scope, f"stale:{spec.id}:{model}", {
                "state": "stale", "provider": provider, "model": model, "adapter": spec.id,
                "title": "Caching stopped working",
                "body": (f"The last {STALE_THRESHOLD} requests to {provider} {model} reused nothing from the prompt cache. "
                         "Check AI setup again, or ask your assistant to look at the cache adapter.")})

    def rejected(self, scope: Any, spec: Any, provider: str, model: str) -> None:
        """The provider refused the adapter's hint (CACHE-SPEC retry)."""
        try:
            self._notice(scope, f"rejected:{spec.id}:{model}", {
                "state": "rejected", "provider": provider, "model": model, "adapter": spec.id,
                "title": "Caching stopped working",
                "body": (f"{provider} refused Vault's prompt cache hint for {model}; Vault turned that adapter off. "
                         "Requests still work, without the cache hint.")})
        except Exception:
            LOGGER.warning("cache_watch_failed provider=%s", provider)

    def _notice(self, scope, state_key: str, payload: dict[str, Any]) -> None:
        from psycopg.types.json import Jsonb
        with self._connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                """INSERT INTO vault_private.vault_background_events
                     (event_id, user_id, workspace_id, source_kind, source_id, payload_json, state)
                   VALUES (%s,%s,%s,'cache_notice',%s,%s,'pending')
                   ON CONFLICT (user_id, workspace_id, source_kind, source_id) DO NOTHING RETURNING event_id""",
                (str(uuid4()), scope.user_id, scope.workspace_id, state_key[:500], Jsonb(payload)))
            created = cursor.fetchone() is not None
        if created and self._notify is not None:
            self._notify(user_id=scope.user_id, workspace_id=scope.workspace_id, kind="cache_notice",
                         title=payload["title"], body=payload["body"],
                         payload={key: value for key, value in payload.items() if key not in {"title", "body"}})


def pending_notices(cursor: Any, user_id: str, workspace_id: str) -> list[dict[str, Any]]:
    """Notices the coordinator has not mentioned yet; they are marked as told here."""
    cursor.execute(
        """UPDATE vault_private.vault_background_events SET state='processed'
           WHERE user_id=%s AND workspace_id=%s AND source_kind='cache_notice' AND state='pending'
           RETURNING payload_json""", (user_id, workspace_id))
    rows = cursor.fetchall()
    notices = []
    for row in rows:
        value = row["payload_json"] if isinstance(row, dict) else row[0]
        notices.append({key: value.get(key) for key in ("state", "provider", "model", "adapter", "body")})
    return notices
