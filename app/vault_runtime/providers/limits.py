"""Provider failure labels and known usage limits.

A failed model call gets one plain label the coordinator can act on:
- usage_limit: the account's plan limit is used up until a reset time (ChatGPT 5-hour window)
- no_credits: an API key with no credits left
- rate_limited: too many requests right now; a later try works
- provider_unavailable: the provider could not be reached or answered with a server error
- auth: the provider refused the key or sign-in

When a usage limit is reported, Vault remembers the reset time for that person, so it does not
start coordinator turns that can only fail before then (each would still send the whole prompt).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import re
import threading
from typing import Any

LABELS = {
    "usage_limit": "The AI account's usage limit was reached.",
    "no_credits": "The AI account's API key has no credits left.",
    "rate_limited": "The AI provider asked Vault to slow down for a moment.",
    "provider_unavailable": "The AI provider could not be reached.",
    "auth": "The AI provider refused the account's key or sign-in.",
}


@dataclass(frozen=True, slots=True)
class Failure:
    label: str
    resets_at: datetime | None = None

    def message(self) -> str:
        text = LABELS[self.label]
        if self.resets_at is not None:
            text += f" It resets at {self.resets_at.astimezone(timezone.utc).isoformat(timespec='minutes')} (UTC)."
        return text


def _status(error: BaseException) -> int | None:
    for candidate in (getattr(error, "status_code", None), getattr(getattr(error, "response", None), "status_code", None)):
        if isinstance(candidate, int):
            return candidate
    match = re.search(r"Error code: (\d{3})", str(error))
    return int(match.group(1)) if match else None


def classify(error: BaseException | str | None) -> Failure | None:
    """The label for a provider error, or None when it is not a provider failure."""
    if error is None:
        return None
    seen: set[int] = set()
    current: Any = error
    while isinstance(current, BaseException) and id(current) not in seen:
        seen.add(id(current))
        found = _classify_one(current)
        if found is not None:
            return found
        current = current.__cause__ or current.__context__
    return _classify_one(error) if isinstance(error, str) else None


def _classify_one(error: BaseException | str) -> Failure | None:
    text = str(error)
    lowered = text.lower()
    status = None if isinstance(error, str) else _status(error)
    if "usage_limit_reached" in lowered or "usage limit has been reached" in lowered:
        return Failure("usage_limit", _reset_time(text))
    if "insufficient_quota" in lowered or "credit_balance_exhausted" in lowered or "no credits" in lowered:
        return Failure("no_credits")
    if status == 429 or "rate limit" in lowered or "ratelimit" in lowered:
        return Failure("rate_limited", _reset_time(text))
    if status in {401, 403} or "invalid api key" in lowered or "unauthorized" in lowered:
        return Failure("auth")
    if (status is not None and status >= 500) or "connecterror" in lowered or "connection error" in lowered \
            or "timed out" in lowered:
        return Failure("provider_unavailable")
    return None


def _reset_time(text: str) -> datetime | None:
    match = re.search(r"['\"]resets_at['\"]\s*:\s*(\d{9,11})", text)
    if match:
        return datetime.fromtimestamp(int(match.group(1)), tz=timezone.utc)
    match = re.search(r"['\"]resets_in_seconds['\"]\s*:\s*(\d+)", text)
    if match:
        return datetime.now(timezone.utc) + timedelta(seconds=int(match.group(1)))
    return None


_LIMITS: dict[tuple[str, str], datetime] = {}
_LOCK = threading.Lock()


def note(user_id: str | None, workspace_id: str | None, failure: Failure | None) -> None:
    """Remember a usage limit for this person (a limit without a reset time lasts 15 minutes)."""
    if not user_id or not workspace_id or failure is None or failure.label != "usage_limit":
        return
    until = failure.resets_at or datetime.now(timezone.utc) + timedelta(minutes=15)
    with _LOCK:
        _LIMITS[(user_id, workspace_id)] = max(until, _LIMITS.get((user_id, workspace_id), until))


def limited_until(user_id: str, workspace_id: str) -> datetime | None:
    with _LOCK:
        until = _LIMITS.get((user_id, workspace_id))
        if until is not None and until <= datetime.now(timezone.utc):
            _LIMITS.pop((user_id, workspace_id), None)
            return None
        return until


def clear(user_id: str, workspace_id: str) -> None:
    """A successful call after the reset: the limit is over."""
    with _LOCK:
        _LIMITS.pop((user_id, workspace_id), None)


def describe_failure(code: str | None, message: str | None) -> str | None:
    """A failure label line for the coordinator, from a stored failure code and message."""
    if not code:
        return None
    if code in LABELS:
        return f"Failure label: {code}. {message or LABELS[code]}"
    return f"Failure label: {code}." + (f" {message[:300]}" if message else "")
