"""Coordinator-built cache adapters (DCI CACHE-BUILDER).

Three chat tools, the only way an agent can touch adapters:
- cache_adapter_draft: validate an adapter file and save it as a draft (nothing else is written)
- cache_adapter_test: two identical calls on the owner's own account, with the draft applied,
  and the cached tokens of the second call reported (recorded in usage under the owner)
- cache_adapter_activate: stops for the owner's Approve/Decline card; approved adapters apply
  from then on, in this workspace only (owner decision pending; private is the safer default)
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from . import CacheSpecError, parse_spec, set_workspace_specs

# A fixed, cacheable prefix of about 1,500 tokens for the test calls.
_TEST_PREFIX = " ".join(["Vault prompt cache test. This paragraph only fills a stable prefix so the provider can cache it;"
                         " it carries no task."] * 90)


class CacheAdapterStore:
    def __init__(self, *, database_url: str) -> None:
        self._database_url = database_url

    def _connect(self):
        import psycopg
        return psycopg.connect(self._database_url, connect_timeout=5)

    def save_draft(self, user_id: str, workspace_id: str, raw: Any) -> str:
        spec = parse_spec(raw, source="workspace")
        from psycopg.types.json import Jsonb
        with self._connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                """INSERT INTO vault_private.vault_ai_cache_adapters
                     (workspace_id, adapter_id, spec_json, state, created_by_user_id)
                   VALUES (%s,%s,%s,'draft',%s)
                   ON CONFLICT (workspace_id, adapter_id) DO UPDATE SET spec_json=EXCLUDED.spec_json,
                     state='draft', test_json=NULL, updated_at=now()""",
                (workspace_id, spec.id, Jsonb(raw), user_id))
        self.load(user_id, workspace_id)
        return spec.id

    def get(self, workspace_id: str, adapter_id: str) -> dict[str, Any] | None:
        with self._connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                """SELECT spec_json, state, test_json FROM vault_private.vault_ai_cache_adapters
                   WHERE workspace_id=%s AND adapter_id=%s""", (workspace_id, adapter_id))
            row = cursor.fetchone()
        return None if row is None else {"spec": row[0], "state": row[1], "test": row[2]}

    def record_test(self, workspace_id: str, adapter_id: str, result: dict[str, Any]) -> None:
        from psycopg.types.json import Jsonb
        with self._connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                """UPDATE vault_private.vault_ai_cache_adapters SET test_json=%s, updated_at=now()
                   WHERE workspace_id=%s AND adapter_id=%s""", (Jsonb(result), workspace_id, adapter_id))

    def set_state(self, user_id: str, workspace_id: str, adapter_id: str, state: str) -> None:
        with self._connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                """UPDATE vault_private.vault_ai_cache_adapters SET state=%s, updated_at=now()
                   WHERE workspace_id=%s AND adapter_id=%s RETURNING adapter_id""", (state, workspace_id, adapter_id))
            if cursor.fetchone() is None:
                raise ValueError("Unknown cache adapter.")
        self.load(user_id, workspace_id)

    def load(self, user_id: str, workspace_id: str) -> None:
        """Make the workspace's approved adapters the ones the runner uses."""
        with self._connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                """SELECT spec_json FROM vault_private.vault_ai_cache_adapters
                   WHERE workspace_id=%s AND state='active' ORDER BY updated_at DESC""", (workspace_id,))
            rows = cursor.fetchall()
        specs = []
        for row in rows:
            try:
                specs.append(parse_spec(row[0], source="workspace"))
            except CacheSpecError:
                continue
        set_workspace_specs(user_id, workspace_id, tuple(specs))

    def load_all(self) -> None:
        with self._connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                """SELECT DISTINCT a.workspace_id, m.user_id FROM vault_private.vault_ai_cache_adapters a
                   JOIN vault_private.local_workspace_memberships m ON m.workspace_id=a.workspace_id
                   WHERE a.state='active' AND m.membership_type='owner'""")
            rows = cursor.fetchall()
        for workspace_id, user_id in rows:
            self.load(str(user_id), str(workspace_id))


def register_cache_adapter_tools(*, catalog: Any, database_url: str, credentials: Any, runner: Any = None) -> CacheAdapterStore:
    from app.vault_runtime.system_agents.inventory import AgentKind
    from app.vault_runtime.tools.definitions import ToolDefinition, ToolInvocationResult
    store = CacheAdapterStore(database_url=database_url)

    def draft(context, arguments) -> ToolInvocationResult:
        raw = arguments.get("adapter")
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                return ToolInvocationResult("The adapter must be a JSON object.", is_error=True)
        try:
            adapter_id = store.save_draft(context.user_id, context.workspace_id, raw)
        except CacheSpecError as exc:
            return ToolInvocationResult("The adapter is invalid: " + "; ".join(exc.problems), is_error=True,
                                        structured_content={"problems": exc.problems})
        return ToolInvocationResult(f"Draft {adapter_id} saved. Test it with cache_adapter_test before asking to turn it on.",
                                    structured_content={"adapterId": adapter_id, "state": "draft"})

    def test(context, arguments) -> ToolInvocationResult:
        adapter_id = str(arguments.get("adapterId") or "")
        row = store.get(context.workspace_id, adapter_id)
        if row is None:
            return ToolInvocationResult("Unknown cache adapter.", is_error=True)
        spec = parse_spec(row["spec"], source="workspace")
        try:
            result = run_test(spec, credentials=credentials, user_id=context.user_id,
                              workspace_id=context.workspace_id, model=str(arguments.get("model") or ""), runner=runner)
        except Exception as exc:
            result = {"passed": False, "reason": f"The test call failed: {type(exc).__name__}."}
        store.record_test(context.workspace_id, adapter_id, result)
        return ToolInvocationResult(json.dumps(result), structured_content=result, is_error=not result.get("passed"))

    def activate(context, arguments) -> ToolInvocationResult:
        # The approval gate stops this call for the owner's Approve/Decline card before it runs.
        adapter_id = str(arguments.get("adapterId") or "")
        row = store.get(context.workspace_id, adapter_id)
        if row is None:
            return ToolInvocationResult("Unknown cache adapter.", is_error=True)
        if arguments.get("approve") is False:
            store.set_state(context.user_id, context.workspace_id, adapter_id, "declined")
            return ToolInvocationResult(f"{adapter_id} stays off.")
        if not (row.get("test") or {}).get("passed"):
            return ToolInvocationResult("Run cache_adapter_test first; only a passing adapter can be turned on.", is_error=True)
        store.set_state(context.user_id, context.workspace_id, adapter_id, "active")
        return ToolInvocationResult(f"{adapter_id} is on for this workspace.", structured_content={"state": "active"})

    common = dict(effect_class="read", audiences=frozenset({AgentKind.VOICE}), conversation_only=True)
    catalog.register(ToolDefinition(
        tool_id="builtin.cache-adapter-draft.v1", name="cache_adapter_draft",
        description=("Save a prompt cache adapter draft for a provider Vault has no adapter for. The adapter is a JSON "
                     "object: id, version 1, description, match {providers, modelApis, models}, group {place: body|header|"
                     "none, name}, body (constant fields), include, retention, usage {input, cached, written}, minTokens. "
                     "It cannot contain addresses, keys or code. Research the provider's caching documentation first."),
        input_schema={"type": "object", "properties": {"adapter": {"type": "object"}}, "required": ["adapter"],
                      "additionalProperties": False},
        handler=draft, **common))
    catalog.register(ToolDefinition(
        tool_id="builtin.cache-adapter-test.v1", name="cache_adapter_test",
        description=("Test a cache adapter draft: two identical calls on the owner's account with the draft applied; "
                     "reports the cached tokens of the second call. Uses a small amount of the owner's usage."),
        input_schema={"type": "object", "properties": {"adapterId": {"type": "string"}, "model": {"type": "string"}},
                      "required": ["adapterId", "model"], "additionalProperties": False},
        handler=test, **common))
    catalog.register(ToolDefinition(
        tool_id="builtin.cache-adapter-activate.v1", name="cache_adapter_activate",
        description="Ask the owner to turn on a tested cache adapter for this workspace. Shows an Approve/Decline card.",
        input_schema={"type": "object", "properties": {"adapterId": {"type": "string"}, "approve": {"type": "boolean"}},
                      "required": ["adapterId"], "additionalProperties": False},
        handler=activate, effect_class="write", audiences=frozenset({AgentKind.VOICE}), conversation_only=True))
    try:
        store.load_all()
    except Exception:
        pass   # The table is created by migration 0009; until then there is nothing to load.
    return store


def run_test(spec, *, credentials: Any, user_id: str, workspace_id: str, model: str, runner: Any = None) -> dict[str, Any]:
    """Two identical calls with the draft applied; pass when the second reports cached tokens."""
    from app.vault_runtime import model_usage
    from app.vault_runtime.background_agent.sdk_runner import run_agent_turn
    from app.vault_runtime.providers import endpoint_for
    if not model:
        raise ValueError("model is required")
    provider = "openai" if spec.providers[0] == "openai-chatgpt" else spec.providers[0]
    principal = type("ScopedPrincipal", (), {"user_id": user_id, "workspace_id": workspace_id})()
    credential = credentials.resolve(principal, provider,
                                     auth_method="chatgpt_oauth" if spec.providers[0] == "openai-chatgpt" else None)
    endpoint = endpoint_for(provider, credential)
    seen: list[Any] = []
    options = dict(api_key=credential.value, model=model, base_url=endpoint.base_url, reasoning_effort="none",
                   max_turns=1, agent_name="Vault cache adapter test", instructions=_TEST_PREFIX,
                   input_text="Reply with OK.", model_response_sink=seen.append, cache_spec_override=spec,
                   cache_group="cache-adapter-test", **endpoint.runner_options())
    with model_usage.usage_scope(user_id, workspace_id, "cache_adapter_test"):
        for _ in range(2):
            asyncio.run((runner or run_agent_turn)(**options))
    usage = getattr(seen[-1], "usage", None) if seen else None
    counts = model_usage.from_sdk_usage(usage)
    cached = counts.cached_tokens or 0
    return {"passed": cached > 0, "cachedTokens": cached, "inputTokens": counts.input_tokens,
            "reason": None if cached > 0 else "The second call reused nothing from the cache."}
