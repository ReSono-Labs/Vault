"""Model checks for AI setup (DCI PROV-CHECKS; design 2026-11-24-ai-setup-wizard.md, Checks).

A check is fixed Vault code that does one job's real work once on the chosen account and model
and validates the result. It is never decided by an agent. Usage is recorded with purpose
``check``. Results are stored per workspace, job, account (provider and sign-in method) and model;
a pass is reused for 30 days unless the check itself changed (CHECK_VERSIONS) or the owner asks
to check again. A failed check never changes a setting.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import logging
import secrets
import time
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict

from .jobs import JOBS

logger = logging.getLogger(__name__)

# Bump a job's number when its check changes; stored passes for older numbers are not reused.
CHECK_VERSIONS = {"assistant": 1, "background": 1, "voice": 1, "web_search": 1, "routing": 1,
                  "transcription": 1, "embeddings": 1}
REUSE_DAYS = 30
TIME_LIMITS = {"voice": 20.0}
DEFAULT_TIME_LIMIT = 15.0
ROUTING_LIMIT_SECONDS = 1.5          # conversation runtime presentation_timeout_seconds
BACKGROUND_MIN_CONTEXT = 64_000


@dataclass(frozen=True, slots=True)
class CheckResult:
    job: str
    provider_key: str
    auth_method: str
    model_key: str
    # None: Vault cannot check this combination here (the reason says when it is checked).
    passed: bool | None
    reason: str | None = None
    measured_ms: int | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    checked_at: str | None = None
    reused: bool = False

    def summary(self) -> dict[str, object]:
        return {"job": self.job, "providerKey": self.provider_key, "authMethod": self.auth_method,
                "modelKey": self.model_key, "passed": self.passed, "reason": self.reason,
                "measuredMs": self.measured_ms, "detail": self.detail, "checkedAt": self.checked_at,
                "reused": self.reused}


class _CheckFailed(Exception):
    def __init__(self, reason: str, **detail: Any) -> None:
        super().__init__(reason)
        self.reason, self.detail = reason, detail


class _BackgroundShape(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["done"]
    value: str
    items: list[str]


class ModelChecks:
    def __init__(self, *, database_url: str | None, credentials: Any, realtime_providers: Any = None,
                 runner: Callable[..., Any] | None = None, web_search: Callable[..., Any] | None = None,
                 embedder: Callable[[], Any] | None = None, clock: Callable[[], float] = time.monotonic,
                 connector: Callable[..., Any] | None = None) -> None:
        from app.vault_runtime.background_agent.sdk_runner import run_agent_turn
        from app.vault_runtime.web_search import run_web_search
        self._database_url, self._credentials = database_url, credentials
        self._realtime = realtime_providers
        self._runner = runner or run_agent_turn
        self._web_search = web_search or run_web_search
        self._embedder = embedder
        self._clock = clock
        self._connector = connector

    # ---- public --------------------------------------------------------------------------------

    def check(self, principal: Any, *, job: str, provider_key: str, model_key: str,
              auth_method: str | None = None, force: bool = False) -> CheckResult:
        if job not in JOBS:
            raise ValueError("Unknown AI job.")
        provider_key, model_key = str(provider_key), str(model_key or "")
        if job != "embeddings" and not model_key:
            raise ValueError("modelKey is required")
        credential = None
        if job != "embeddings":
            credential = self._credentials.resolve(
                principal, provider_key, "live_transcription" if job == "transcription" else None,
                auth_method=auth_method)
        method = str(getattr(credential, "auth_method", None) or auth_method or "api_key")
        if not force:
            stored = self.stored(principal, job=job, provider_key=provider_key, auth_method=method,
                                 model_key=model_key)
            if stored is not None and stored.passed:
                return stored
        from app.vault_runtime.model_usage import scope_for
        started = self._clock()
        try:
            with scope_for(principal, "check"):
                detail = self._run(principal, job, provider_key, method, model_key, credential)
            result = CheckResult(job, provider_key, method, model_key, True,
                                 detail.pop("note", None), int((self._clock() - started) * 1000), detail)
        except _Unchecked as exc:
            return CheckResult(job, provider_key, method, model_key, None, exc.reason)
        except _CheckFailed as exc:
            result = CheckResult(job, provider_key, method, model_key, False, exc.reason,
                                 exc.detail.pop("measured_ms", None) or int((self._clock() - started) * 1000),
                                 exc.detail)
        except Exception as exc:
            # The exception type only: provider messages can echo request content.
            logger.warning("model_check_failed job=%s provider=%s error=%s", job, provider_key, type(exc).__name__)
            result = CheckResult(job, provider_key, method, model_key, False, _plain_failure(exc),
                                 int((self._clock() - started) * 1000))
        return self._save(principal, result)

    def stored(self, principal: Any, *, job: str, provider_key: str, auth_method: str,
               model_key: str) -> CheckResult | None:
        """A stored result for this exact choice, when still usable (same check, under 30 days)."""
        if not self._database_url:
            return None
        with self._connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                """SELECT passed, reason, measured_ms, detail_json, check_version, checked_at
                   FROM vault_private.vault_ai_model_checks
                   WHERE workspace_id=%s AND job=%s AND provider_key=%s AND auth_method=%s AND model_key=%s""",
                (principal.workspace_id, job, provider_key, auth_method, model_key))
            row = cursor.fetchone()
        if row is None or int(row[4]) != CHECK_VERSIONS[job]:
            return None
        checked_at = row[5]
        if checked_at < datetime.now(timezone.utc) - timedelta(days=REUSE_DAYS):
            return None
        return CheckResult(job, provider_key, auth_method, model_key, bool(row[0]), row[1], row[2],
                           dict(row[3] or {}), checked_at.isoformat(), reused=True)

    def results(self, principal: Any) -> list[dict[str, object]]:
        """Every stored result for the workspace (the wizard shows them next to each choice)."""
        if not self._database_url:
            return []
        with self._connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                """SELECT job, provider_key, auth_method, model_key, passed, reason, measured_ms, detail_json,
                          check_version, checked_at FROM vault_private.vault_ai_model_checks
                   WHERE workspace_id=%s ORDER BY job, provider_key, model_key""", (principal.workspace_id,))
            rows = cursor.fetchall()
        cutoff = datetime.now(timezone.utc) - timedelta(days=REUSE_DAYS)
        return [CheckResult(str(r[0]), str(r[1]), str(r[2]), str(r[3]), bool(r[4]), r[5], r[6], dict(r[7] or {}),
                            r[9].isoformat(), reused=True).summary()
                | {"current": int(r[8]) == CHECK_VERSIONS.get(str(r[0])) and r[9] >= cutoff}
                for r in rows]

    # ---- the checks ----------------------------------------------------------------------------

    def _run(self, principal, job, provider_key, method, model_key, credential) -> dict[str, Any]:
        if job == "assistant":
            return self._tool_check(provider_key, credential, model_key)
        if job == "background":
            detail = self._tool_check(provider_key, credential, model_key)
            detail.update(self._format_check(provider_key, credential, model_key))
            return detail
        if job == "routing":
            return self._routing_check(principal, provider_key, credential, model_key)
        if job == "web_search":
            return self._web_search_check(principal, provider_key, credential, model_key)
        if job == "voice":
            return self._voice_check(provider_key, credential, model_key)
        if job == "transcription":
            return self._transcription_check(provider_key, credential, model_key)
        return self._embeddings_check(provider_key, model_key)

    def _agent(self, provider_key, credential, model_key, **options):
        from .endpoints import ProviderUnavailableError, endpoint_for
        try:
            endpoint = endpoint_for(provider_key, credential)
        except ProviderUnavailableError as exc:
            raise _CheckFailed(str(exc)) from exc
        limit = DEFAULT_TIME_LIMIT
        coroutine = self._runner(api_key=credential.value, model=model_key, base_url=endpoint.base_url,
                                 reasoning_effort="low", max_turns=options.pop("max_turns", 3),
                                 **endpoint.runner_options(), **options)
        try:
            return asyncio.run(asyncio.wait_for(coroutine, timeout=limit))
        except TimeoutError as exc:
            raise _CheckFailed(f"No answer within {int(limit)} s.") from exc

    def _tool_check(self, provider_key, credential, model_key) -> dict[str, Any]:
        """Main assistant: call a harmless tool with a given value and report its result back."""
        from agents import function_tool
        value = "check-" + secrets.token_hex(3)
        calls: list[str] = []

        @function_tool(name_override="vault_check_echo")
        def vault_check_echo(text: str) -> str:
            """Return the given text with a confirmation code. Call it exactly once."""
            calls.append(text)
            return f"confirmed {text} code {value[::-1]}"

        answer = self._agent(provider_key, credential, model_key, agent_name="Vault model check",
                             instructions=("You are running a short self-test. Call the vault_check_echo tool once "
                                           f"with the text {value}, then reply with the exact code it returns."),
                             input_text="Run the self-test now.", function_tools=[vault_check_echo])
        if not calls:
            raise _CheckFailed("This model did not call the tool.")
        if value not in calls[0]:
            raise _CheckFailed("This model called the tool with the wrong value.")
        if value[::-1] not in str(answer):
            raise _CheckFailed("This model did not use the tool's result in its answer.")
        return {"toolCall": True}

    def _format_check(self, provider_key, credential, model_key) -> dict[str, Any]:
        """Background work: a structured result in an exact shape, and enough context."""
        value = "fmt-" + secrets.token_hex(3)
        try:
            output = self._agent(provider_key, credential, model_key, agent_name="Vault model check",
                                 instructions=("Return a result with status 'done', value "
                                               f"'{value}' and items ['a', 'b']."),
                                 input_text="Return the result now.", output_type=_BackgroundShape, max_turns=1)
            shape = _BackgroundShape.model_validate(output)
        except _CheckFailed:
            raise
        except Exception as exc:
            raise _CheckFailed("This model could not return the required format.") from exc
        if shape.value != value or shape.items != ["a", "b"]:
            raise _CheckFailed("This model could not return the required format.")
        detail: dict[str, Any] = {"structuredOutput": True}
        from .catalog import model as catalog_model
        entry = catalog_model(provider_key, model_key)
        if entry is None or entry.context_limit is None:
            detail["note"] = "Context size unknown; Vault assumes it is enough."
        elif entry.context_limit < BACKGROUND_MIN_CONTEXT:
            raise _CheckFailed(f"This model's context ({entry.context_limit:,} tokens) is under the "
                               f"{BACKGROUND_MIN_CONTEXT:,} background work needs.")
        else:
            detail["contextLimit"] = entry.context_limit
        return detail

    def _routing_check(self, principal, provider_key, credential, model_key) -> dict[str, Any]:
        """Faster tool choice: one routing question with known choices, answered in time."""
        from app.vault_runtime.decision_routing.openai_transport import (
            OpenAIDecisionTransport, SharedModelDecisionTransport)
        payload = {"model": model_key, "input": json.dumps({"phase": "provisional",
                   "user_input": "What will the weather be in Paris tomorrow?", "context_sources": []}),
                   "questions": [{"type": "choice", "name": "workflow",
                                  "instructions": "Choose the tool that answers the request.",
                                  "choices": [{"value": "weather_forecast", "description": "Weather forecasts for a place and day."},
                                              {"value": "calendar_list", "description": "The user's calendar events."},
                                              {"value": "__fallback__", "description": "No tool is needed or intent is unclear."}]}]}
        if provider_key == "openai" and getattr(credential, "auth_method", "api_key") == "api_key":
            store = _FixedCredential(credential)
            transport = OpenAIDecisionTransport(credential_resolver=store, principal=principal, model=model_key)
        else:
            transport = SharedModelDecisionTransport(credential_resolver=self._credentials, principal=principal,
                                                     runner=self._runner,
                                                     access=(provider_key, credential, model_key),
                                                     usage_purpose="check")
        started = self._clock()
        try:
            # A slower answer is still measured, so the message can say how slow it was.
            response = transport.evaluate(payload, timeout_seconds=DEFAULT_TIME_LIMIT)
        except Exception as exc:
            status, code = getattr(transport, "last_failure", None) or (None, None)
            if status == 429 and code in {"insufficient_quota", "credit_balance_exhausted"}:
                raise _CheckFailed("This API key has no credits left. Add credits in your OpenAI account.") from exc
            if status in {401, 403}:
                raise _CheckFailed("The provider rejected this account's key.") from exc
            if status == 404:
                raise _CheckFailed("The provider does not offer this model to this account.") from exc
            if status == 429:
                raise _CheckFailed("The provider's usage limit was reached; try again later.") from exc
            raise _CheckFailed("This model could not answer a tool-choice question.") from exc
        elapsed = self._clock() - started
        answers = response.get("answers") if isinstance(response, dict) else None
        answer = answers[0] if isinstance(answers, list) and answers and isinstance(answers[0], dict) else {}
        if answer.get("choice") != "weather_forecast":
            raise _CheckFailed("This model chose the wrong tool for a simple request.", measured_ms=int(elapsed * 1000))
        if elapsed > ROUTING_LIMIT_SECONDS:
            raise _CheckFailed(f"Answered in {elapsed:.1f} s; this job needs under {ROUTING_LIMIT_SECONDS} s.",
                               measured_ms=int(elapsed * 1000))
        return {"choice": "weather_forecast", "seconds": round(elapsed, 3)}

    def _web_search_check(self, principal, provider_key, credential, model_key) -> dict[str, Any]:
        from types import SimpleNamespace
        # The search reads only who it is for; a check has no tool call or session of its own.
        context = SimpleNamespace(user_id=principal.user_id, workspace_id=principal.workspace_id)
        try:
            result = self._web_search(credentials=self._credentials, context=context, query="current date",
                                      access=(provider_key, credential, model_key), usage_purpose="check")
        except Exception as exc:
            text = str(exc)
            if "needs an OpenAI" in text:
                raise _CheckFailed(text) from exc
            raise _CheckFailed("Search ran but returned no sources.") from exc
        sources = result.get("results") or []
        if not sources:
            raise _CheckFailed("Search ran but returned no sources.")
        return {"sources": len(sources)}

    def _voice_check(self, provider_key, credential, model_key) -> dict[str, Any]:
        """Start a realtime speech session with the model, wait for it to start, close it."""
        if self._realtime is None:
            raise _Unchecked("Voice checks are unavailable in this Vault.")
        try:
            provider = self._realtime.require(provider_key)
        except Exception as exc:
            raise _CheckFailed("This account does not offer realtime speech.") from exc
        if provider_key == "openai" and getattr(credential, "auth_method", "api_key") == "chatgpt_oauth":
            # The ChatGPT sign-in only opens a session from the browser's own audio connection.
            raise _Unchecked("Checked when your first voice call starts.")
        from app.vault_runtime.voice.provider import RealtimeSessionRequest
        descriptor = provider.descriptor
        request = RealtimeSessionRequest(model_key=model_key, connection_mode=descriptor.connection_mode,
                                         instructions="Vault voice check.", voice=descriptor.default_voice)
        try:
            started = provider.create_realtime_session(request, credential=credential)
        except Exception as exc:
            raise _CheckFailed("This account does not offer realtime speech for this model.") from exc
        if provider_key in {"xai", "gemini"}:
            _open_websocket_session(provider_key, started, model_key, limit=TIME_LIMITS["voice"])
        return {"protocol": getattr(started, "protocol", None) or descriptor.protocol}

    def _transcription_check(self, provider_key, credential, model_key) -> dict[str, Any]:
        if provider_key != "openai" or getattr(credential, "auth_method", "api_key") != "api_key":
            raise _CheckFailed("Live transcription needs an OpenAI API key.")
        if self._realtime is None:
            raise _Unchecked("Transcription checks are unavailable in this Vault.")
        from app.vault_runtime.voice.provider import RealtimeSessionRequest
        try:
            self._realtime.require("openai").create_realtime_session(
                RealtimeSessionRequest(model_key=model_key, connection_mode="webrtc", session_type="transcription",
                                       input_audio_transcription_model=model_key,
                                       input_audio_transcription_delay="low"),
                credential=credential)
        except Exception as exc:
            raise _CheckFailed("No transcription session could be opened with this model.") from exc
        # Opening the session proves the key and model; Vault ships no audio clip to play yet.
        return {"session": True, "note": "Session opened; audio is tested in your first call."}

    def _embeddings_check(self, provider_key, model_key) -> dict[str, Any]:
        if provider_key != "builtin":
            raise _CheckFailed("Memory search uses Vault's built-in model.")
        if self._embedder is None:
            raise _Unchecked("The built-in memory search model is checked when Vault starts.")
        vector = self._embedder().embed("Vault memory search check.")
        if not vector:
            raise _CheckFailed("This model is not an embeddings model.")
        return {"dimensions": len(vector)}

    # ---- storage ------------------------------------------------------------------------------

    def _connect(self):
        if self._connector is not None:
            return self._connector(self._database_url)
        import psycopg
        return psycopg.connect(self._database_url, connect_timeout=5)

    def _save(self, principal, result: CheckResult) -> CheckResult:
        checked = datetime.now(timezone.utc)
        if self._database_url:
            with self._connect() as connection, connection.cursor() as cursor:
                cursor.execute(
                    """INSERT INTO vault_private.vault_ai_model_checks
                         (workspace_id, job, provider_key, auth_method, model_key, passed, reason, measured_ms,
                          detail_json, check_version, checked_at)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s)
                       ON CONFLICT (workspace_id, job, provider_key, auth_method, model_key) DO UPDATE SET
                         passed=EXCLUDED.passed, reason=EXCLUDED.reason, measured_ms=EXCLUDED.measured_ms,
                         detail_json=EXCLUDED.detail_json, check_version=EXCLUDED.check_version,
                         checked_at=EXCLUDED.checked_at""",
                    (principal.workspace_id, result.job, result.provider_key, result.auth_method, result.model_key,
                     bool(result.passed), (result.reason or None) and str(result.reason)[:500], result.measured_ms,
                     json.dumps(result.detail, default=str), CHECK_VERSIONS[result.job], checked))
        return CheckResult(result.job, result.provider_key, result.auth_method, result.model_key, result.passed,
                           result.reason, result.measured_ms, result.detail, checked.isoformat())


class _Unchecked(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _FixedCredential:
    """Credential resolver for one already-resolved candidate credential."""
    def __init__(self, credential: Any) -> None:
        self._credential = credential

    def resolve(self, *_args: Any, **_kwargs: Any) -> Any:
        return self._credential


def _open_websocket_session(provider_key: str, started: Any, model_key: str, *, limit: float) -> None:
    """xAI and Gemini check the model only when the socket opens: open it, wait for the provider
    to accept the session, and close it. No audio is sent."""
    from websockets.sync.client import connect
    url = started.websocket_url
    try:
        if provider_key == "gemini":
            target = f"{url}?access_token={started.client_secret}"
            with connect(target, open_timeout=limit, close_timeout=2) as socket:
                socket.send(json.dumps(started.session_update_event))
                reply = json.loads(socket.recv(timeout=limit))
                if "setupComplete" not in reply:
                    raise _CheckFailed("This account does not offer realtime speech for this model.")
            return
        with connect(url, subprotocols=[started.websocket_protocol], open_timeout=limit, close_timeout=2) as socket:
            socket.send(json.dumps(started.session_update_event))
            deadline = time.monotonic() + limit
            while time.monotonic() < deadline:
                event = json.loads(socket.recv(timeout=max(0.1, deadline - time.monotonic())))
                kind = str(event.get("type") or "")
                if kind == "error":
                    raise _CheckFailed("This account does not offer realtime speech for this model.")
                if kind in {"session.updated", "session.created"}:
                    return
    except _CheckFailed:
        raise
    except Exception as exc:
        raise _CheckFailed("This account does not offer realtime speech for this model.") from exc
    raise _CheckFailed("The speech session did not start in time.")


def _plain_failure(exc: Exception) -> str:
    """A short reason without secrets or provider payloads."""
    text = str(exc)
    lowered = text.lower()
    if "401" in text or "403" in text or "unauthorized" in lowered or "invalid api key" in lowered:
        return "The provider rejected this account's key or sign-in."
    if "404" in text or "not found" in lowered or "does not exist" in lowered:
        return "The provider does not offer this model to this account."
    if "credit" in lowered or "insufficient_quota" in lowered:
        return "This API key has no credits left. Add credits in your provider account."
    if "429" in text or "rate limit" in lowered or "quota" in lowered:
        return "The provider's usage limit was reached; try again later."
    if "timed out" in lowered or "timeout" in lowered:
        return f"No answer within {int(DEFAULT_TIME_LIMIT)} s."
    if "connect" in lowered:
        return "The provider could not be reached."
    return "The check could not complete with this model."
