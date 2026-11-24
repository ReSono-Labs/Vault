"""0006: token usage per model call (CACHE-USAGE). No prompt or answer text.

Idempotent. Do not edit after release; add a new migration.
"""

from __future__ import annotations

STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS vault_private.vault_model_usage (
      usage_id bigserial PRIMARY KEY,
      user_id text NOT NULL REFERENCES vault_private.local_users(user_id) ON DELETE CASCADE,
      workspace_id text NOT NULL REFERENCES vault_private.local_workspaces(workspace_id) ON DELETE CASCADE,
      provider text NOT NULL,
      model text,
      purpose text NOT NULL,
      input_tokens integer CHECK (input_tokens IS NULL OR input_tokens >= 0),
      cached_tokens integer CHECK (cached_tokens IS NULL OR cached_tokens >= 0),
      cache_write_tokens integer CHECK (cache_write_tokens IS NULL OR cache_write_tokens >= 0),
      output_tokens integer CHECK (output_tokens IS NULL OR output_tokens >= 0),
      reasoning_tokens integer CHECK (reasoning_tokens IS NULL OR reasoning_tokens >= 0),
      created_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_vault_model_usage_scope_created
    ON vault_private.vault_model_usage (workspace_id, user_id, created_at DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_vault_model_usage_purpose
    ON vault_private.vault_model_usage (purpose, created_at DESC)
    """,
)


def apply(cursor) -> None:
    for statement in STATEMENTS:
        cursor.execute(statement)
