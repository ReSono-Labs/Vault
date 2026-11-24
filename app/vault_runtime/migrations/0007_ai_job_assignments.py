"""0007: which account and model each AI job uses (PROV-REGISTRY), and model check results
(PROV-CHECKS). A job with no row keeps today's behaviour (the selected provider and its
background model), so existing installs change nothing until the owner finishes AI setup.

Idempotent. Do not edit after release; add a new migration.
"""

from __future__ import annotations

JOBS = ("assistant", "background", "voice", "web_search", "routing", "transcription", "embeddings")

STATEMENTS = (
    f"""
    CREATE TABLE IF NOT EXISTS vault_private.vault_ai_job_assignments (
      workspace_id text NOT NULL REFERENCES vault_private.local_workspaces(workspace_id) ON DELETE CASCADE,
      job text NOT NULL CHECK (job IN ({", ".join(repr(job) for job in JOBS)})),
      -- 'off' turns an optional job off; otherwise a provider key with a configured account.
      provider_key text NOT NULL,
      auth_method text CHECK (auth_method IS NULL OR auth_method IN ('api_key','chatgpt_oauth','gemini_oauth','xai_oauth')),
      model_key text,
      changed_by_user_id text REFERENCES vault_private.local_users(user_id) ON DELETE SET NULL,
      updated_at timestamptz NOT NULL DEFAULT now(),
      PRIMARY KEY (workspace_id, job)
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS vault_private.vault_ai_model_checks (
      workspace_id text NOT NULL REFERENCES vault_private.local_workspaces(workspace_id) ON DELETE CASCADE,
      job text NOT NULL CHECK (job IN ({", ".join(repr(job) for job in JOBS)})),
      provider_key text NOT NULL,
      auth_method text NOT NULL,
      model_key text NOT NULL,
      passed boolean NOT NULL,
      reason text CHECK (reason IS NULL OR length(reason) <= 500),
      measured_ms integer CHECK (measured_ms IS NULL OR measured_ms >= 0),
      detail_json jsonb NOT NULL DEFAULT '{{}}'::jsonb,
      check_version integer NOT NULL,
      checked_at timestamptz NOT NULL DEFAULT now(),
      PRIMARY KEY (workspace_id, job, provider_key, auth_method, model_key)
    )
    """,
)


def apply(cursor) -> None:
    for statement in STATEMENTS:
        cursor.execute(statement)
