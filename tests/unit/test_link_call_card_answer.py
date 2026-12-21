"""Link call cards: the owner's answer on a card shown during a Link voice call reaches the call's
voice model (``POST /link-companion/voice/sessions/{id}/card-answer``, forwarded unchanged by
Link's chat engine). The body rules are Link's (engine ``valid_card_answer``)."""
from types import SimpleNamespace

import pytest

from app.vault_runtime.local_api.app import VaultLocalApiApp
from app.vault_runtime.voice import card_answer
from app.vault_runtime.voice.companion import CompanionVoiceError


class Health:
    def health(self):
        return {"schemaReady": True, "backend": "test"}


OWNER = SimpleNamespace(user_id="user-1", workspace_id="workspace-1")


class Call:
    def __init__(self, protocol="openai-realtime", *, open_=True):
        self.protocol, self.open = protocol, open_
        self.closed, self.closing = False, None
        self.sent, self.last_activity = [], 0.0

    def send(self, event):
        if not self.open:
            return False
        self.sent.append(event)
        return True


class Service:
    def __init__(self, call):
        self.calls = {"vs-1": call}

    def call(self, principal, session_id):
        call = self.calls.get(session_id)
        if call is None or principal is not OWNER:
            raise CompanionVoiceError("not_found")
        return call


def app_with(call):
    app = VaultLocalApiApp(store=Health(), token="secret")
    service = Service(call)
    app._companion_voice_service = lambda: service

    def principal(headers):
        if headers.get("Authorization") != "Bearer companion-token":
            raise PermissionError("not paired")
        return OWNER
    app._link_companion_principal = principal
    return app


def post(app, body, *, session="vs-1", token="companion-token"):
    import json
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return app.handle(method="POST", target=f"/link-companion/voice/sessions/{session}/card-answer",
                      headers={"Authorization": f"Bearer {token}"}, body=raw)


DONE = {"card_id": "c-7", "card_revision": 3, "action": {"kind": "done", "label": "Done"},
        "text": 'Done: "Call Riverside Auto" [card c-7]'}


def test_a_card_button_on_the_call_reaches_the_voice_model_as_the_users_words():
    call = Call()
    response = post(app_with(call), DONE)
    assert response.status_code == 200
    assert response.payload == {"status": "delivered", "card_id": "c-7"}
    item, reply = call.sent
    assert item["type"] == "conversation.item.create"
    assert item["item"]["role"] == "user"
    assert item["item"]["content"] == [{"type": "input_text", "text":
        '[The user answered a card on their phone during this call] Done: "Call Riverside Auto" [card c-7]'}]
    assert reply == {"type": "response.create"}
    assert call.last_activity > 0


def test_an_interactive_card_event_with_values_passes():
    call = Call()
    body = {"card_id": "form-1", "card_revision": 0, "action": {"kind": "event", "label": "submit"},
            "text": 'Event "submit" on "Visit" [card form-1]: name=Sam Ortiz', "event": "submit",
            "closes": True, "values": {"name": "Sam Ortiz"}}
    assert post(app_with(call), body).status_code == 200
    assert "name=Sam Ortiz" in call.sent[0]["item"]["content"][0]["text"]


@pytest.mark.parametrize("protocol,kind", [("openai-live", "session.commentary.append"),
                                           ("openai-live-client", "session.context.append")])
def test_gpt_live_gets_it_as_speakable_context(protocol, kind):
    call = Call(protocol)
    assert post(app_with(call), DONE).status_code == 200
    assert [event["type"] for event in call.sent] == [kind]
    assert "[card c-7]" in str(call.sent[0])


@pytest.mark.parametrize("change", [
    {"extra": 1},
    {"card_id": ""},
    {"card_id": "a\nb"},
    {"card_id": "x" * 257},
    {"card_revision": -1},
    {"card_revision": True},
    {"card_revision": "3"},
    {"action": {"kind": "open", "label": "Open"}},
    {"action": {"kind": "done"}},
    {"action": {"kind": "done", "label": "L", "url": "https://example.com"}},
    {"action": {"kind": "done", "label": "a\u0007"}},
    {"text": ""},
    {"text": 5},
    {"note": 5},
    {"event": "submit"},                   # an event only with kind "event"
    {"closes": True},                      # closes only with an event
    {"action": {"kind": "event", "label": "submit"}},  # kind "event" needs its event
])
def test_anything_but_the_phones_answer_is_refused(change):
    call = Call()
    body = {**DONE, **change}
    response = post(app_with(call), body)
    assert response.status_code == 400
    assert call.sent == []


def test_bounds_and_bad_json():
    call = Call()
    app = app_with(call)
    assert post(app, {**DONE, "text": "x" * 16_385}).status_code == 413
    assert post(app, {**DONE, "note": "x" * 16_385}).status_code == 413
    assert post(app, b"[1, 2]").status_code == 400
    assert post(app, b"{not json").status_code == 400
    assert post(app, b"x" * 65_537).status_code == 413
    assert call.sent == []


def test_only_the_paired_companion_on_its_own_call():
    call = Call()
    app = app_with(call)
    assert post(app, DONE, token="someone-else").status_code == 401
    assert post(app, DONE, session="vs-other").status_code == 404
    assert call.sent == []


def test_an_ending_call_or_a_closed_sideband_is_not_ready():
    ending = Call()
    ending.closing = "ended"
    assert post(app_with(ending), DONE).status_code == 409
    assert ending.sent == []
    down = Call(open_=False)
    response = post(app_with(down), DONE)
    assert response.status_code == 409


def test_a_long_answer_is_cut_for_the_voice_model_but_keeps_its_card_tag():
    answer = card_answer.parse({**DONE, "text": "[card c-7] " + "word " * 1000})
    (item, _) = card_answer.events("openai-realtime", answer)
    text = item["item"]["content"][0]["text"]
    assert "[card c-7]" in text
    assert len(text) <= len("[The user answered a card on their phone during this call] ") + card_answer.MAX_SPOKEN
