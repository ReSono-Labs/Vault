# Link steer (STEER-GLOBAL SG-4)

Link's owner can send a new instruction while a Vault chat turn still runs ("Steer"). Link calls
`POST /link/v1/responses/{turn_id}/steer` with `{text, link_conversation, message_id}` and an
`Idempotency-Key`, using the paired companion bearer (`link_companion/front_door.py` `_steer`).

- **Inbox.** `conversation/steer.py` keeps one inbox per owner turn whose model run is open. The inbox
  opens when the turn's tools are built (`ConversationToolRuntime.function_tools`, which returns
  `TurnFunctionTools` with `steer_source`) and closes when the model run ends
  (`sdk_runner.run_agent_turn`). A Vault wake or check-in turn has none.
- **Delivery.** `sdk_runner` installs `SteerInputFilter` as `RunConfig.call_model_input_filter`. Before
  each model call it adds every accepted steer as a user item, at the place it was first added (after
  the items of the call it was first seen before). A tool that is running finishes first.
- **Answers.** `200 {"accepted": true}`; `404` unknown turn; `409 turn_ended` (the turn is not running,
  is stopping, or its model run ended); `409 approval_pending` while an approval waits (a steer never
  answers one); `409 key_conflict` (same key, other text); `429 steer_limit_exceeded` (16 per turn);
  `400` bad text (1..16,384 characters). The same key twice is one steer.
- **Capabilities.** `/link/v1/capabilities` reports `responses_steer: true`.
- **Not stored.** Steers live in memory with the model run (a turn does not survive a restart) and are
  not written as conversation events: a new event kind needs a schema migration, and an applied
  migration this code does not know stops an older Vault from starting (rollback). The turn's answer
  reflects the steer; Vault's history list does not show the steer text.

Tests: `tests/unit/test_link_steer.py` (a real Agents SDK run: a steer sent while a tool runs is in the
next model call, at the same place on later calls), `tests/integration/test_front_door_postgres.py`.
