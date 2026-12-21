"""Owner steer for a running chat turn (Link STEER-GLOBAL SG-4, Link SHAREDUX C-STEER v2).

Link's owner can send a new instruction while a Vault turn still runs. Link calls Vault's Front Door
``POST /link/v1/responses/{turn_id}/steer`` (``link_companion/front_door.py``); the text goes into
this turn's inbox. Before every later model call of the turn, the OpenAI Agents SDK runs
``RunConfig.call_model_input_filter`` (``background_agent/sdk_runner.py``), which adds each accepted
steer as a user item. The filter changes only that call's input, so it adds every accepted steer on
each later call too, at the place it was first added (right after the items the model had then).

Rules:
- Only an owner turn whose model run is open has an inbox (a Vault wake or check-in turn has none).
- Text only, 1..16,384 characters, at most 16 steers per turn; the same key twice is one steer, the
  same key with other text is a conflict.
- A steer never answers an approval: the Front Door refuses it while one waits.

In memory only, as the turn's model run is: a turn does not survive a Vault restart.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from threading import Lock
from time import monotonic
from typing import Any

MAX_STEERS = 16
MAX_STEER_TEXT = 16_384
MAX_OPEN_TURNS = 256
# An inbox left open this long (a run that never closed it) is dropped.
STALE_SECONDS = 2 * 3600
STEER_PREFIX = "The owner sent this while you were working (Link): "


class SteerError(Exception):
    """Why a steer was not taken: ``turn_ended``, ``key_conflict``, ``steer_limit_exceeded``,
    ``invalid_input``."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass
class _Inbox:
    opened: float
    steers: list[tuple[str, str]] = field(default_factory=list)   # (key, text), in order


_LOCK = Lock()
_INBOXES: dict[tuple[str, str, str], _Inbox] = {}


def _key(principal: Any, turn_id: str) -> tuple[str, str, str]:
    return str(principal.user_id), str(principal.workspace_id), str(turn_id)


class TurnSteers:
    """One open turn's inbox, as its model run reads it."""

    def __init__(self, key: tuple[str, str, str]) -> None:
        self._key = key

    def texts(self) -> list[str]:
        with _LOCK:
            inbox = _INBOXES.get(self._key)
            return [text for _, text in inbox.steers] if inbox else []

    def close(self) -> None:
        """The run ended: no later model call can see a steer, so none is taken."""
        with _LOCK:
            _INBOXES.pop(self._key, None)


def open_turn(principal: Any, turn_id: str) -> TurnSteers:
    """The turn's model run starts: it takes steers until :meth:`TurnSteers.close`."""
    key = _key(principal, turn_id)
    now = monotonic()
    with _LOCK:
        for stale in [k for k, v in _INBOXES.items() if now - v.opened > STALE_SECONDS]:
            _INBOXES.pop(stale)
        while len(_INBOXES) >= MAX_OPEN_TURNS:
            _INBOXES.pop(min(_INBOXES, key=lambda k: _INBOXES[k].opened))
        _INBOXES.setdefault(key, _Inbox(opened=now))
    return TurnSteers(key)


def accept(principal: Any, turn_id: str, text: str, key: str) -> None:
    """Take one steer for the running turn, or raise :class:`SteerError`."""
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_STEER_TEXT:
        raise SteerError("invalid_input")
    if not isinstance(key, str) or not 1 <= len(key) <= 256:
        raise SteerError("invalid_input")
    text = text.strip()
    with _LOCK:
        inbox = _INBOXES.get(_key(principal, turn_id))
        if inbox is None:
            raise SteerError("turn_ended")
        for seen_key, seen_text in inbox.steers:
            if seen_key == key:
                if seen_text != text:
                    raise SteerError("key_conflict")
                return
        if len(inbox.steers) >= MAX_STEERS:
            raise SteerError("steer_limit_exceeded")
        inbox.steers.append((key, text))


def is_open(principal: Any, turn_id: str) -> bool:
    with _LOCK:
        return _key(principal, turn_id) in _INBOXES


def steer_item(text: str) -> dict[str, Any]:
    """One accepted steer as the model sees it: a user message, marked as the owner's steer."""
    return {"role": "user", "content": STEER_PREFIX + text}


class SteerInputFilter:
    """``RunConfig.call_model_input_filter`` for one model run: adds the turn's accepted steers.

    A steer first seen before a model call is placed after the input items of that call; every
    later call gets it again at the same place (its index in the SDK's own input, which only
    grows at the end during a run), so the model's view of the turn stays the same."""

    def __init__(self, source: TurnSteers) -> None:
        self._source = source
        self._placed: list[tuple[int, str]] = []

    def __call__(self, data: Any) -> Any:
        from agents.run_config import ModelInputData

        items = list(data.model_data.input)
        texts = self._source.texts()
        for text in texts[len(self._placed):]:
            self._placed.append((len(items), text))
        if not self._placed:
            return data.model_data
        out: list[Any] = []
        placed = iter(self._placed)
        pending = next(placed, None)
        for index, item in enumerate(items):
            while pending is not None and pending[0] == index:
                out.append(steer_item(pending[1]))
                pending = next(placed, None)
            out.append(item)
        while pending is not None:
            out.append(steer_item(pending[1]))
            pending = next(placed, None)
        return ModelInputData(input=out, instructions=data.model_data.instructions)


class TurnFunctionTools(list):
    """The function tools of one owner chat turn, carrying the turn's steer inbox for the model run
    (``sdk_runner.run_agent_turn`` reads ``steer_source``)."""

    steer_source: TurnSteers | None = None
