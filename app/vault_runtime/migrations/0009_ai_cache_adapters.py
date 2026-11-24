"""0009: cache adapters drafted by the coordinator (DCI CACHE-BUILDER).

A row holds one adapter file (the same schema as the built-in ones in providers/cache/builtin),
its last test result, and its state. Adapters are private to the workspace that drafted them and
apply only after the owner approves them (state 'active').

Idempotent. Do not edit after release; add a new migration.
"""

from __future__ import annotations

STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS vault_private.vault_ai_cache_adapters (
      workspace_id text NOT NULL REFERENCES vault_private.local_workspaces(workspace_id) ON DELETE CASCADE,
      adapter_id text NOT NULL CHECK (adapter_id ~ '^[a-z0-9][a-z0-9-]{0,62}$'),
      spec_json jsonb NOT NULL CHECK (jsonb_typeof(spec_json) = 'object'),
      state text NOT NULL CHECK (state IN ('draft','active','declined')),
      test_json jsonb,
      created_by_user_id text REFERENCES vault_private.local_users(user_id) ON DELETE SET NULL,
      updated_at timestamptz NOT NULL DEFAULT now(),
      PRIMARY KEY (workspace_id, adapter_id)
    )
    """,
)


def apply(cursor) -> None:
    for statement in STATEMENTS:
        cursor.execute(statement)
