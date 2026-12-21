from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class AgentTurnObservation:
    model_turns: int
    reasoning_summaries: tuple[str, ...]


async def run_agent_turn(
    *,
    api_key: str,
    model: str,
    instructions: str,
    input_text: Any,
    base_url: str | None,
    reasoning_effort: str,
    max_turns: int,
    agent_name: str,
    mcp_server: object | None = None,
    function_tools: list[Any] | None = None,
    observation_sink: Callable[[AgentTurnObservation], None] | None = None,
    output_type: type[Any] | None = None,
    model_response_sink: Callable[[Any], None] | None = None,
    text_delta_sink: Callable[[str], None] | None = None,
    cancel_requested: Callable[[], bool] | None = None,
    model_api: str = "responses",
    send_reasoning: bool = True,
    usage_provider: str | None = None,
    provider_key: str | None = None,
    provider_settings: dict[str, str] | None = None,
    cache_group: str | None = None,
    cache_spec_override: Any = None,
) -> Any:
    """Run one OpenAI Agents SDK turn and return the final output text.

    The single agent-execution path for every runtime agent (text, memory
    review, and future agents): one provider, one model-settings construction,
    one streamed/subscription vs sync/platform branch. Tracing stays disabled
    and no parallel agent loop is created. Callers own any MCP server
    lifecycle and pass the entered server in.
    """
    from agents import Agent, ModelSettings, RunConfig, RunHooks, Runner, set_tracing_disabled
    from agents.models.openai_provider import OpenAIProvider
    from openai import AsyncOpenAI, DefaultAsyncHttpxClient
    from openai.types.shared import Reasoning

    set_tracing_disabled(True)
    if model_api not in {"responses", "chat_completions", "any_llm"}:
        raise ValueError("Unsupported model API.")
    client = provider = None
    agent_model: Any = model
    if model_api == "any_llm":
        # Anthropic, Bedrock, Vertex and Azure OpenAI (providers/any_llm_adapter.py).
        from app.vault_runtime.providers.any_llm_adapter import build_model
        agent_model = build_model(str(provider_key), model, api_key, base_url, provider_settings)
    else:
        client = AsyncOpenAI(
            api_key=api_key,
            base_url=base_url,
            http_client=DefaultAsyncHttpxClient(),
        )
        provider = OpenAIProvider(openai_client=client, use_responses=model_api == "responses")
    from app.vault_runtime import model_usage
    from app.vault_runtime.providers import cache as prompt_cache
    scope = model_usage.current_scope()
    # cache_spec_override: a draft adapter under test (CACHE-BUILDER); otherwise the matching one.
    cache_spec = cache_spec_override or prompt_cache.spec_for(
        usage_provider or model_usage.provider_for_base_url(base_url), None, model_api, model,
        user_id=getattr(scope, "user_id", None), workspace_id=getattr(scope, "workspace_id", None))
    cache_kwargs = prompt_cache.model_settings_kwargs(
        cache_spec, prompt_cache.group_key(getattr(scope, "user_id", None), getattr(scope, "workspace_id", None),
                                           agent_name, model, cache_group), model_api=model_api)
    responses_seen = [0]
    # A chat turn's tools carry its steer inbox (conversation/steer.py); other runs have none.
    steer_source = getattr(function_tools, "steer_source", None)

    async def attempt(cache_settings):
            model_settings = ModelSettings(
                reasoning=Reasoning(effort=reasoning_effort, summary="auto")
                if reasoning_effort != "none" and send_reasoning else None,
                store=False if base_url and model_api == "responses" else None,
                **cache_settings,
            )
            agent = Agent(
                name=agent_name,
                instructions=instructions,
                model=agent_model,
                model_settings=model_settings,
                mcp_servers=[mcp_server] if mcp_server is not None else [],
                tools=function_tools or [],
                output_type=output_type,
            )
            run_config = RunConfig(model_provider=provider) if provider is not None else RunConfig()
            if steer_source is not None:
                # Link STEER-GLOBAL (SG-4): the owner's steers reach every later model call.
                from app.vault_runtime.conversation.steer import SteerInputFilter
                run_config.call_model_input_filter = SteerInputFilter(steer_source)
            class ObservationHooks(RunHooks):
                async def on_llm_start(self, _context, _agent, _system_prompt, _input_items) -> None:
                    if cancel_requested is not None and cancel_requested():
                        raise asyncio.CancelledError()

                async def on_llm_end(self, _context, _agent, response) -> None:
                    responses_seen[0] += 1
                    _record_usage(base_url, model, agent_name, response, provider=usage_provider)
                    if model_response_sink is not None:
                        # A required source sink must succeed before the SDK can
                        # dispatch this response's tools. Never swallow capture loss.
                        model_response_sink(response)
                    _observe((response,), observation_sink)

            if base_url or text_delta_sink is not None or cancel_requested is not None:
                streamed = Runner.run_streamed(
                    agent, input=input_text, run_config=run_config, max_turns=max_turns,
                    hooks=ObservationHooks(),
                )
                async def watch_cancel():
                    while not streamed.is_complete:
                        if cancel_requested is not None and cancel_requested():
                            streamed.cancel(mode="immediate")
                            return
                        await asyncio.sleep(0.1)

                watcher = asyncio.create_task(watch_cancel()) if cancel_requested is not None else None
                events = streamed.stream_events()
                try:
                    async for event in events:
                        if text_delta_sink is not None and getattr(event,"type",None)=="raw_response_event":
                            data = event.data
                            if getattr(data,"type",None)=="response.output_text.delta":
                                text_delta_sink(data.delta)
                    if cancel_requested is not None and cancel_requested():
                        raise asyncio.CancelledError()
                except BaseException:
                    # A failed durable delta/source consumer is not permission for
                    # the SDK's background run loop to continue dispatching tools.
                    streamed.cancel(mode="immediate")
                    try:
                        async for _ in events:
                            pass  # Drain cancellation without delivering lost source.
                    except BaseException:
                        pass  # Preserve the original capture/cancellation failure.
                    raise
                finally:
                    if watcher is not None:
                        watcher.cancel()
                        await asyncio.gather(watcher,return_exceptions=True)
                    # Close the stream generator here, in the same coroutine/context that
                    # iterated it. The SDK wraps the stream in model_run_context_stream,
                    # whose `with model_run_context(owner)` resets a ContextVar on exit.
                    # If the generator is instead finalized later (GC or a foreign context
                    # after an immediate cancel), that reset raises "Token created in a
                    # different Context". Explicit aclose() runs GeneratorExit now, so the
                    # reset happens in the right context. Never let cleanup mask the result.
                    aclose = getattr(events,"aclose",None)
                    if aclose is not None:
                        try:
                            await aclose()
                        except BaseException:
                            pass
                if streamed.run_loop_exception is not None:
                    raise streamed.run_loop_exception
                return streamed.final_output if output_type is not None else str(streamed.final_output)
            result = await Runner.run(
                agent, input=input_text, run_config=run_config, max_turns=max_turns,
                hooks=ObservationHooks(),
            )
            return result.final_output if output_type is not None else str(result.final_output)

    try:
        try:
            return await attempt(cache_kwargs)
        except Exception as exc:
            # A provider that refuses the cache hint (a 400 naming it) before any answer: once more
            # without it, and the adapter is not used again in this process (CACHE-SPEC).
            if not cache_kwargs or responses_seen[0] or not prompt_cache.rejected_hint(cache_spec, exc):
                raise
            prompt_cache.mark_stale(cache_spec)
            model_usage.cache_rejected(cache_spec, usage_provider or model_usage.provider_for_base_url(base_url), model)
            return await attempt({})
    finally:
        if steer_source is not None:
            steer_source.close()
        if provider is not None:
            await provider.aclose()
        if client is not None:
            await client.close()
        if model_api == "any_llm":
            await agent_model.close()


def run_agent_turn_sync(**kwargs) -> str:
    """Synchronous wrapper for callers that do not already run an event loop."""
    return asyncio.run(run_agent_turn(**kwargs))


def build_openai_sdk_provider(*, api_key: str, base_url: str | None, model_api: str = "responses"):
    """Construct the shared AsyncOpenAI client and OpenAIProvider pair for SDK runs."""
    from agents import set_tracing_disabled
    from agents.models.openai_provider import OpenAIProvider
    from openai import AsyncOpenAI, DefaultAsyncHttpxClient

    set_tracing_disabled(True)
    client = AsyncOpenAI(
        api_key=api_key,
        base_url=base_url,
        http_client=DefaultAsyncHttpxClient(),
    )
    if model_api not in {"responses", "chat_completions"}:
        raise ValueError("Unsupported model API.")
    provider = OpenAIProvider(openai_client=client, use_responses=model_api == "responses")
    return client, provider


def _record_usage(base_url: str | None, model: str, purpose: str, response: object, *,
                  provider: str | None = None) -> None:
    """Token usage for one model response (CACHE-USAGE); never raises into the run."""
    from app.vault_runtime import model_usage
    try:
        model_usage.record(provider or model_usage.provider_for_base_url(base_url), model, purpose,
                           model_usage.from_sdk_usage(getattr(response, "usage", None)))
    except Exception:
        pass


def _observe(raw_responses: object, sink: Callable[[AgentTurnObservation], None] | None) -> None:
    if sink is None:
        return
    responses = tuple(raw_responses) if isinstance(raw_responses, (list, tuple)) else ()
    summaries: list[str] = []
    for response in responses:
        for item in getattr(response, "output", ()):
            if getattr(item, "type", None) != "reasoning":
                continue
            for summary in getattr(item, "summary", ()):
                text = str(getattr(summary, "text", "")).strip()
                if text:
                    summaries.append(text[:16_384])
    sink(AgentTurnObservation(len(responses), tuple(summaries)))
