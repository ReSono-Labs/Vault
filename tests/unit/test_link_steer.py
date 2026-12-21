"""Link STEER-GLOBAL (SG-4): the owner's steer for a running chat turn reaches the next model call.

- A steer sent while a tool runs is in the next model call's input, right after the tool result,
  and stays there (same place) on every later call of the turn.
- A steer after the turn's model run ended answers 409 ``turn_ended``.
- The same key twice is one steer; the same key with other text is ``key_conflict``; 16 at most.
- A steer never answers an approval: 409 ``approval_pending`` while one waits.
- Front Door capabilities report ``responses_steer``.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from agents import Agent, FunctionTool, RunConfig, Runner
from agents.items import ModelResponse
from agents.models.interface import Model
from agents.usage import Usage
from openai.types.responses import ResponseFunctionToolCall, ResponseOutputMessage, ResponseOutputText

from app.vault_runtime.conversation import steer
from app.vault_runtime.link_companion import front_door

OWNER = SimpleNamespace(user_id="user-dana", workspace_id="ws-riverside")


def _texts(items):
    out = []
    for item in items:
        if isinstance(item, dict) and item.get("role") == "user":
            content = item.get("content")
            out.append(content if isinstance(content, str) else json.dumps(content))
        elif isinstance(item, dict) and item.get("type") == "function_call_output":
            out.append("tool:" + str(item.get("output")))
    return out


class _ScriptedModel(Model):
    """Call 1: one tool call; call 2: a tool call again; call 3: the answer. Records each input."""

    def __init__(self):
        self.inputs = []

    async def get_response(self, system_instructions, input, *args, **kwargs):
        self.inputs.append(list(input) if isinstance(input, list) else [input])
        n = len(self.inputs)
        if n < 3:
            output = [ResponseFunctionToolCall(id=f"call-{n}", call_id=f"call-{n}", name="slow_tool",
                                               type="function_call", arguments="{}")]
        else:
            output = [ResponseOutputMessage(id="msg", role="assistant", status="completed", type="message",
                                            content=[ResponseOutputText(type="output_text", text="Done, trains only.",
                                                                        annotations=[])])]
        return ModelResponse(output=output, usage=Usage(requests=1), response_id=f"resp-{n}")

    async def stream_response(self, *args, **kwargs):
        raise AssertionError("not streamed")
        yield


def test_a_steer_sent_while_a_tool_runs_reaches_the_next_model_call_and_stays_in_place():
    source = steer.open_turn(OWNER, "turn-tool")
    model = _ScriptedModel()
    calls = []

    async def slow_tool(_context, _raw):
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            steer.accept(OWNER, "turn-tool", "Only trains, please", "key-1")
        return "tool result %d" % len(calls)

    tool = FunctionTool(name="slow_tool", description="Works a while", params_json_schema={"type": "object", "properties": {}},
                        on_invoke_tool=slow_tool, strict_json_schema=False)
    agent = Agent(name="ReSono Voice Agent", instructions="x", model=model, tools=[tool])
    config = RunConfig(call_model_input_filter=steer.SteerInputFilter(source))
    result = asyncio.run(Runner.run(agent, input="Plan my trip", run_config=config, max_turns=6))
    source.close()
    assert result.final_output == "Done, trains only."
    first, second, third = (_texts(i) for i in model.inputs)
    marked = steer.STEER_PREFIX + "Only trains, please"
    assert marked not in first, "no steer before it was sent"
    assert second[-1] == marked and second[-2] == "tool:tool result 1", "right after the tool result"
    assert third.index(marked) == second.index(marked), "the same place on every later call"
    assert third.count(marked) == 1
    assert not steer.is_open(OWNER, "turn-tool"), "closed with the run"


def test_the_inbox_rules():
    with pytest.raises(steer.SteerError) as ended:
        steer.accept(OWNER, "turn-none", "x", "k")
    assert ended.value.code == "turn_ended"
    source = steer.open_turn(OWNER, "turn-rules")
    steer.accept(OWNER, "turn-rules", " Use the short form ", "k1")
    steer.accept(OWNER, "turn-rules", "Use the short form", "k1")
    assert source.texts() == ["Use the short form"], "the same key twice is one steer"
    with pytest.raises(steer.SteerError) as conflict:
        steer.accept(OWNER, "turn-rules", "Something else", "k1")
    assert conflict.value.code == "key_conflict"
    for n in range(2, steer.MAX_STEERS + 1):
        steer.accept(OWNER, "turn-rules", f"steer {n}", f"k{n}")
    with pytest.raises(steer.SteerError) as limit:
        steer.accept(OWNER, "turn-rules", "one more", "k-extra")
    assert limit.value.code == "steer_limit_exceeded"
    for bad in ("", "   ", "x" * (steer.MAX_STEER_TEXT + 1)):
        with pytest.raises(steer.SteerError):
            steer.accept(OWNER, "turn-rules", bad, "k-bad")
    other = SimpleNamespace(user_id="user-other", workspace_id="ws-riverside")
    with pytest.raises(steer.SteerError):
        steer.accept(other, "turn-rules", "not yours", "k-o")
    source.close()


class _Store:
    def __init__(self, state="running", cancel=False):
        self.state, self.cancel = state, cancel

    def turn_conversation(self, principal, turn_id):
        if turn_id == "missing":
            raise LookupError(turn_id)
        return "conv-1"

    def status(self, principal, conversation_id, turn_id):
        return {"state": self.state, "cancelRequested": self.cancel}


def _steer(runtime, turn_id, payload=None, key="msg-1", monkeypatch=None, run_view=None):
    if monkeypatch is not None:
        monkeypatch.setattr(front_door, "_legacy", lambda *a, **kw: (200, run_view or {"state": "running"}))
    return front_door.handle(runtime, OWNER, method="POST", path=f"/link/v1/responses/{turn_id}/steer",
                             payload=payload or {"text": "Only trains", "link_conversation": "sess-1", "message_id": "m-1"},
                             idempotency_key=key)


def test_the_front_door_steer_route(monkeypatch):
    runtime = SimpleNamespace(store=_Store())
    source = steer.open_turn(OWNER, "turn-fd")
    status, body = _steer(runtime, "turn-fd", monkeypatch=monkeypatch)
    assert (status, body["accepted"]) == (200, True)
    assert source.texts() == ["Only trains"]
    again = _steer(runtime, "turn-fd", monkeypatch=monkeypatch)
    assert again[0] == 200 and source.texts() == ["Only trains"], "same Idempotency-Key, one steer"
    # A pending approval: never steered (a steer never answers one).
    with pytest.raises(front_door.FrontDoorError) as held:
        _steer(runtime, "turn-fd", key="msg-2", monkeypatch=monkeypatch,
               run_view={"state": "running", "approval": {"id": "ap-1"}})
    assert (held.value.status, held.value.code) == (409, "approval_pending")
    assert source.texts() == ["Only trains"]
    # The turn's model run ended.
    source.close()
    with pytest.raises(front_door.FrontDoorError) as ended:
        _steer(runtime, "turn-fd", key="msg-3", monkeypatch=monkeypatch)
    assert (ended.value.status, ended.value.code) == (409, "turn_ended")
    # A finished or stopping turn, and an unknown one.
    steer.open_turn(OWNER, "turn-done")
    for store in (_Store(state="completed"), _Store(cancel=True)):
        with pytest.raises(front_door.FrontDoorError) as done:
            _steer(SimpleNamespace(store=store), "turn-done", monkeypatch=monkeypatch)
        assert done.value.status == 409
    steer.open_turn(OWNER, "turn-done").close()
    with pytest.raises(front_door.FrontDoorError) as missing:
        _steer(runtime, "missing", monkeypatch=monkeypatch)
    assert missing.value.status == 404
    with pytest.raises(front_door.ChatRejected):
        _steer(runtime, "turn-fd", payload={"text": "x", "extra": 1}, monkeypatch=monkeypatch)


def test_capabilities_report_steer():
    assert front_door.capabilities(images=False)["operations"]["responses_steer"] is True


def test_a_chat_turns_tools_carry_its_inbox_and_a_wake_turn_has_none():
    from app.vault_runtime.conversation_tools.runtime import ConversationToolRuntime

    def runtime(key):
        tools = ConversationToolRuntime(catalog=SimpleNamespace(definitions_for=lambda *a, **kw: ()), authority=None,
                                        store=None, principal=OWNER,
                                        turn=SimpleNamespace(turn_id=f"turn-{key}", submission_key=key),
                                        owner="w1", canceled=lambda: False)
        return tools.function_tools(())

    owner = runtime("link:abc")
    assert isinstance(owner, list) and owner.steer_source is not None and steer.is_open(OWNER, "turn-link:abc")
    owner.steer_source.close()
    wake = runtime("vault-wake:abc:0")
    assert wake.steer_source is None and not steer.is_open(OWNER, "turn-vault-wake:abc:0")


def test_the_runner_installs_the_filter_and_closes_the_inbox(monkeypatch):
    from app.vault_runtime.background_agent import sdk_runner
    seen = {}

    class Done:
        is_complete = True
        run_loop_exception = None
        final_output = "ok"

        def stream_events(self):
            async def none():
                if False:
                    yield None
            return none()

        def cancel(self, mode=None):
            pass

    def run_streamed(agent, input, run_config, max_turns, hooks):
        seen["filter"] = run_config.call_model_input_filter
        return Done()

    monkeypatch.setattr("agents.Runner.run_streamed", run_streamed)
    tools = steer.TurnFunctionTools([])
    tools.steer_source = steer.open_turn(OWNER, "turn-runner")
    answer = asyncio.run(sdk_runner.run_agent_turn(
        api_key="k", model="m", instructions="x", input_text="hi", base_url="http://127.0.0.1:9/v1",
        reasoning_effort="none", max_turns=2, agent_name="ReSono Voice Agent", function_tools=tools,
        cancel_requested=lambda: False))
    assert answer == "ok"
    assert isinstance(seen["filter"], steer.SteerInputFilter)
    assert not steer.is_open(OWNER, "turn-runner")
