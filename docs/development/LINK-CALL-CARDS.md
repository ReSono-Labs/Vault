# Link call cards: the owner's answer during a call

During a Link voice call Vault can show cards on the phone (`link_chat_card_publish`). When the owner
presses a card button (Ask, Done, Save, Dismiss) or sends an interactive card's input, the phone posts the
answer to the call:

`POST /link-companion/voice/sessions/{id}/card-answer` with the paired companion bearer. Link's chat engine
forwards the phone's body unchanged (Link `connector/chat/engine/src/backend/companion_http.rs`, action
`card-answer`):

```json
{"card_id": "c-7", "card_revision": 3, "action": {"kind": "done", "label": "Done"},
 "text": "Done: \"Call Riverside Auto\" [card c-7]",
 "note": "optional", "event": "only with kind event", "closes": true, "values": {}}
```

- **Check.** `voice/card_answer.py` `parse`, the same rules as Link's engine (`store/sessions.rs`
  `valid_card_answer`): only these fields; `card_id` 1..256 bytes without control characters;
  `card_revision` 0..2^53-1; `action.kind` one of ask, done, save, dismiss, event, `action.label` at most
  256 bytes; `text` 1..16,384 bytes (`note` at most 16,384); `event` only and always with kind `event`;
  `closes` only with an event. Body at most 64 KiB.
- **Delivery.** `deliver` gives `text` (the same words a chat card action sends, with its `[card <id>]`
  tag, at most 1,400 characters) to the call's voice model as the user's own words: on Realtime a user
  message and `response.create`, on GPT-Live speakable context. Nothing is stored beyond what the call
  already records.
- **Answers.** `200 {"status": "delivered", "card_id"}`; `400 rejected` (bad body or not JSON);
  `413 bound_exceeded`; `401 not_paired`; `404 not_found` (no such call for this owner); `409 not_ready`
  (the call is ending or its sideband is not open; the phone may press again).

Tests: `tests/unit/test_link_call_card_answer.py`.

Only the Vault container needs a restart after an update (`resono-vault-vault-1`).
