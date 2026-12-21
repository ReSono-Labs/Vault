"""Link call cards: the owner's answer on a card shown during a Link voice call.

Link's phone sends it to ``POST /link-companion/voice/sessions/{id}/card-answer`` (Link's chat
engine forwards the phone's body unchanged, ``companion_http.rs`` ``card-answer``). The body is
the same text a chat card action sends (``CardAction.message`` / ``CardEvent.message``, with its
``[card <id>]`` tag), plus the card and the action:

``{"card_id", "card_revision", "action": {"kind", "label"}, "text", "note"?, "event"?,
"closes"?, "values"?}``

Vault checks it with the same rules as Link's engine (``store/sessions.rs`` ``valid_card_answer``)
and gives ``text`` to the call's voice model as the user's own words, as it would in chat: the
Realtime model gets a user message and a response; GPT-Live gets speakable context. The owner sees
the agent answer on the call.
"""
from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from time import monotonic
from typing import Any

KINDS = frozenset({"ask", "done", "save", "dismiss", "event"})
FIELDS = frozenset({"card_id", "card_revision", "action", "text", "note", "event", "closes", "values"})
MAX_NAME = 256
MAX_TEXT = 16_384  # Link's chat_bounds MAX_MESSAGE_TEXT, in UTF-8 bytes
MAX_REVISION = 9_007_199_254_740_991
MAX_SPOKEN = 1_400  # what one answer gives the voice model (the card tag stays at the start)


class CardAnswerRejected(ValueError):
    """The body is not a call card answer (``code`` is the companion error code)."""

    def __init__(self, code: str = "rejected") -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class CardAnswer:
    card_id: str
    card_revision: int
    kind: str
    label: str
    text: str


def _control(value: str) -> bool:
    return any(unicodedata.category(c) == "Cc" for c in value)


def _plain(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value.encode()) <= MAX_NAME and not _control(value)


def parse(payload: dict[str, Any]) -> CardAnswer:
    """The answer in ``payload``, or ``CardAnswerRejected`` (``bound_exceeded`` for an overlong text)."""
    if not isinstance(payload, dict) or set(payload) - FIELDS:
        raise CardAnswerRejected()
    action = payload.get("action")
    if not isinstance(action, dict) or set(action) - {"kind", "label"}:
        raise CardAnswerRejected()
    kind, label = action.get("kind"), action.get("label")
    revision = payload.get("card_revision")
    text, note = payload.get("text"), payload.get("note")
    if not isinstance(text, str) or (note is not None and not isinstance(note, str)):
        raise CardAnswerRejected()
    if len(text.encode()) > MAX_TEXT or (note is not None and len(note.encode()) > MAX_TEXT):
        raise CardAnswerRejected("bound_exceeded")
    has_event = "event" in payload
    closes = payload.get("closes")
    valid = (_plain(payload.get("card_id"))
             and isinstance(revision, int) and not isinstance(revision, bool) and 0 <= revision <= MAX_REVISION
             and kind in KINDS
             and isinstance(label, str) and len(label.encode()) <= MAX_NAME
             and not _control(label)
             and bool(text)
             and (kind == "event") == has_event
             and (not has_event or _plain(payload.get("event")))
             and ("closes" not in payload or (isinstance(closes, bool) and has_event)))
    if not valid:
        raise CardAnswerRejected()
    return CardAnswer(card_id=payload["card_id"], card_revision=revision, kind=kind, label=label, text=text)


def events(protocol: str, answer: CardAnswer) -> list[dict[str, Any]]:
    """What the call's sideband gets for ``answer``: the user's words for the voice model."""
    words = " ".join(answer.text.split())[:MAX_SPOKEN]
    line = "[The user answered a card on their phone during this call] " + words
    if protocol.startswith("openai-live"):
        from app.vault_runtime.voice.companion import _live_context_event
        event = _live_context_event(line, "speakable", subscription=protocol == "openai-live-client")
        return [event] if event is not None else []
    return [
        {"type": "conversation.item.create",
         "item": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": line}]}},
        {"type": "response.create"},
    ]


def deliver(call: Any, answer: CardAnswer) -> None:
    """Gives ``answer`` to the live call ``call`` (a ``CompanionCall``). ``not_ready`` when the call
    is ending or its sideband is not open (the phone may send it again)."""
    from app.vault_runtime.voice.companion import CompanionVoiceError
    if call.closed or call.closing:
        raise CompanionVoiceError("not_ready")
    for event in events(call.protocol, answer):
        if not call.send(event):
            raise CompanionVoiceError("not_ready", retryable=True)
    call.last_activity = monotonic()
