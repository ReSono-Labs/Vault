"""0008: settings for text-only AI accounts (PROV-REGISTRY).

- custom: an OpenAI-compatible server with its own address (a company gateway, vLLM)
- local: a server on this machine or network (Ollama, LM Studio)
- cloud: a cloud account reached through any-llm that needs its own settings (Azure OpenAI
  resource address, Amazon Bedrock region, Google Vertex project and location)

The account itself (its encrypted key and default models) stays in
vault_voice_provider_credentials under the same provider key. Catalog providers that need
nothing more than a key have no row here. Settings hold no secrets.

Idempotent. Do not edit after release; add a new migration.
"""

from __future__ import annotations

STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS vault_private.vault_ai_custom_endpoints (
      workspace_id text NOT NULL REFERENCES vault_private.local_workspaces(workspace_id) ON DELETE CASCADE,
      provider_key text NOT NULL CHECK (provider_key ~ '^[a-z0-9][a-z0-9-]{0,62}$'),
      display_name text NOT NULL CHECK (length(display_name) BETWEEN 1 AND 120),
      base_url text CHECK (base_url IS NULL OR length(base_url) BETWEEN 8 AND 500),
      kind text NOT NULL CHECK (kind IN ('custom','local','cloud')),
      settings_json jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(settings_json) = 'object'),
      changed_by_user_id text REFERENCES vault_private.local_users(user_id) ON DELETE SET NULL,
      updated_at timestamptz NOT NULL DEFAULT now(),
      PRIMARY KEY (workspace_id, provider_key),
      CHECK (kind = 'cloud' OR base_url IS NOT NULL)
    )
    """,
)


def apply(cursor) -> None:
    for statement in STATEMENTS:
        cursor.execute(statement)
