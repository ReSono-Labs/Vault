"""Workspace-scoped Voice provider secrets adapted from Voice credentials and Phase 5 AES-GCM."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
import ipaddress
import os
import json
import re
import time
from typing import Any
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.vault_runtime.extensions.secrets import LocalMasterKey
from app.vault_runtime.local_identity.models import LocalPrincipal
from app.vault_runtime.voice.provider import ProviderCredential


# OpenAI capabilities that are not available through the ChatGPT subscription (OAuth)
# route. They always use the retained API key, even while OAuth is the selected method.
# Everything else follows the selected method.
# Web search follows the selected method: with ChatGPT sign-in it runs through the Codex Responses
# endpoint (web_search.py), so it needs no API key (owner, 2026-11-23).
API_KEY_CAPABILITIES = frozenset({"live_transcription", "decisions"})


class VoiceProviderCredentialError(RuntimeError):
    code = "voice_provider_credential_error"


class VoiceProviderCredentialStore:
    def __init__(
        self, *, database_url: str, master_key: LocalMasterKey,
        connector: Callable[..., AbstractContextManager[Any]] | None = None,
        google_oauth_client_id: str | None = None,
        google_oauth_client_secret: str | None = None,
    ) -> None:
        self._database_url = database_url
        self._master_key = master_key
        self._connector = connector
        self._google_oauth_client_id = google_oauth_client_id
        self._google_oauth_client_secret = google_oauth_client_secret

    def _connect(self):
        if self._connector is not None:
            return self._connector(self._database_url)
        import psycopg
        return psycopg.connect(self._database_url, connect_timeout=5)

    @staticmethod
    def _require_scope(cursor: Any, principal: LocalPrincipal, *, owner: bool) -> None:
        cursor.execute(
            """SELECT u.is_device_owner FROM vault_private.local_users u
               JOIN vault_private.local_workspace_memberships m ON m.user_id=u.user_id
               JOIN vault_private.local_workspaces w ON w.workspace_id=m.workspace_id
               WHERE u.user_id=%s AND m.workspace_id=%s AND u.status='active'
                 AND m.status='active' AND w.status='active'""",
            (principal.user_id, principal.workspace_id),
        )
        row = cursor.fetchone()
        if row is None or (owner and not bool(row[0])):
            raise VoiceProviderCredentialError("Vault master-account authority is required.")

    @staticmethod
    def _shared_provider_workspace(cursor: Any) -> str:
        """Resolve the permanent master's private workspace as provider authority."""
        cursor.execute(
            """SELECT m.workspace_id
               FROM vault_private.local_users u
               JOIN vault_private.local_workspace_memberships m ON m.user_id=u.user_id
               JOIN vault_private.local_workspaces w ON w.workspace_id=m.workspace_id
               WHERE u.is_device_owner=true AND u.status='active'
                 AND m.membership_type='owner' AND m.status='active' AND w.status='active'
               ORDER BY u.created_at,m.created_at,m.workspace_id LIMIT 1"""
        )
        row = cursor.fetchone()
        if row is None:
            raise VoiceProviderCredentialError("Vault master provider workspace is unavailable.")
        return str(row[0])

    @staticmethod
    def _user_workspace(cursor: Any, user_id: str) -> str:
        cursor.execute(
            """SELECT m.workspace_id FROM vault_private.local_users u
               JOIN vault_private.local_workspace_memberships m ON m.user_id=u.user_id
               JOIN vault_private.local_workspaces w ON w.workspace_id=m.workspace_id
               WHERE u.user_id=%s AND u.status='active' AND m.membership_type='owner'
                 AND m.status='active' AND w.status='active' LIMIT 1""", (user_id,),
        )
        row = cursor.fetchone()
        if row is None:
            raise VoiceProviderCredentialError("Local account is unavailable.")
        return str(row[0])

    def _provider_workspace(self, cursor: Any, principal: LocalPrincipal, provider_key: str) -> tuple[str, str]:
        cursor.execute(
            "SELECT access_mode FROM vault_private.vault_voice_provider_access WHERE user_id=%s AND provider_key=%s",
            (principal.user_id, provider_key),
        )
        row = cursor.fetchone()
        mode = str(row[0]) if row else "shared"
        return (self._user_workspace(cursor, principal.user_id) if mode == "individual" else self._shared_provider_workspace(cursor), mode)

    def status(
        self, principal: LocalPrincipal, provider_key: str = "openai", *,
        default_model_key: str = "gpt-realtime", default_voice: str = "marin",
        default_background_model_key: str = "gpt-5.6-sol",
    ) -> dict[str, object]:
        with self._connect() as connection:
            with connection.cursor() as cursor:
                self._require_scope(cursor, principal, owner=False)
                provider_workspace_id, access_mode = self._provider_workspace(cursor, principal, provider_key)
                cursor.execute(
                    """SELECT model_key,voice,background_model_key,updated_at,auth_method,api_key_configured,
                              EXISTS(SELECT 1 FROM vault_private.vault_ai_oauth_credentials o
                                     WHERE o.workspace_id=vault_voice_provider_credentials.workspace_id
                                       AND o.provider_key=vault_voice_provider_credentials.provider_key)
                       FROM vault_private.vault_voice_provider_credentials
                       WHERE workspace_id=%s AND provider_key=%s""",
                    (provider_workspace_id, provider_key),
                )
                row = cursor.fetchone()
        return {
            "providerKey": provider_key,
            "configured": row is not None,
            "modelKey": str(row[0]) if row else default_model_key,
            "voice": str(row[1]) if row else default_voice,
            "backgroundModelKey": str(row[2]) if row else default_background_model_key,
            "updatedAt": row[3].isoformat() if row else None,
            "accessMode": access_mode,
            "authMethod": str(row[4]) if row else None,
            "apiKeyConnected": bool(row[5]) if row else False,
            "oauthConnected": bool(row[6]) if row else False,
        }

    def account_access_status(self, principal: LocalPrincipal, target_user_id: str, provider_key: str = "openai") -> dict[str, object]:
        with self._connect() as connection:
            with connection.cursor() as cursor:
                self._require_scope(cursor, principal, owner=True)
                target_workspace = self._user_workspace(cursor, target_user_id)
                cursor.execute("SELECT access_mode FROM vault_private.vault_voice_provider_access WHERE user_id=%s AND provider_key=%s", (target_user_id, provider_key))
                policy = cursor.fetchone()
                mode = str(policy[0]) if policy else "shared"
                shared_workspace = self._shared_provider_workspace(cursor)
                cursor.execute("SELECT 1 FROM vault_private.vault_voice_provider_credentials WHERE workspace_id=%s AND provider_key=%s", (shared_workspace, provider_key))
                shared_configured = cursor.fetchone() is not None
                cursor.execute("SELECT 1 FROM vault_private.vault_voice_provider_credentials WHERE workspace_id=%s AND provider_key=%s", (target_workspace, provider_key))
                individual_configured = cursor.fetchone() is not None
        return {"userId": target_user_id, "accessMode": mode, "sharedConfigured": shared_configured, "individualConfigured": individual_configured}

    def set_account_access(
        self, principal: LocalPrincipal, *, target_user_id: str, access_mode: str,
        provider_key: str = "openai", api_key: str | None = None,
        model_key: str = "gpt-realtime", voice: str = "alloy",
        background_model_key: str = "gpt-5.6-sol",
    ) -> None:
        if access_mode not in {"shared", "individual"}:
            raise ValueError("accessMode is invalid")
        with self._connect() as connection:
            with connection.cursor() as cursor:
                self._require_scope(cursor, principal, owner=True)
                target_workspace = self._user_workspace(cursor, target_user_id)
                if access_mode == "individual":
                    secret = _bounded(api_key or "", "apiKey", 4096)
                    if any(character.isspace() for character in secret):
                        raise ValueError("apiKey is malformed")
                    nonce = os.urandom(12)
                    aad = f"{target_workspace}:{provider_key}:voice-provider".encode()
                    ciphertext = AESGCM(self._master_key.load_or_create()).encrypt(nonce, secret.encode(), aad)
                    cursor.execute(
                        """INSERT INTO vault_private.vault_voice_provider_credentials
                             (workspace_id,provider_key,model_key,background_model_key,voice,nonce,ciphertext,changed_by_user_id)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                           ON CONFLICT (workspace_id,provider_key) DO UPDATE SET model_key=EXCLUDED.model_key,
                             background_model_key=EXCLUDED.background_model_key,voice=EXCLUDED.voice,
                             nonce=EXCLUDED.nonce,ciphertext=EXCLUDED.ciphertext,
                             changed_by_user_id=EXCLUDED.changed_by_user_id,updated_at=now()""",
                        (target_workspace,provider_key,_bounded(model_key,"modelKey",255),_bounded(background_model_key,"backgroundModelKey",255),_bounded(voice,"voice",120),nonce,ciphertext,principal.user_id),
                    )
                cursor.execute(
                    """INSERT INTO vault_private.vault_voice_provider_access (user_id,provider_key,access_mode,changed_by_user_id)
                       VALUES (%s,%s,%s,%s) ON CONFLICT (user_id,provider_key) DO UPDATE SET
                       access_mode=EXCLUDED.access_mode,changed_by_user_id=EXCLUDED.changed_by_user_id,updated_at=now()""",
                    (target_user_id,provider_key,access_mode,principal.user_id),
                )

    def update_preferences(
        self,
        principal: LocalPrincipal,
        *,
        provider_key: str,
        model_key: str,
        voice: str,
        background_model_key: str = "gpt-5.6-sol",
    ) -> None:
        provider = _bounded(provider_key, "providerKey", 120)
        model = _bounded(model_key, "modelKey", 255)
        selected_voice = _bounded(voice, "voice", 120)
        background_model = _bounded(background_model_key, "backgroundModelKey", 255)
        with self._connect() as connection:
            with connection.cursor() as cursor:
                self._require_scope(cursor, principal, owner=True)
                provider_workspace_id = self._shared_provider_workspace(cursor)
                cursor.execute(
                    """SELECT auth_method FROM vault_private.vault_voice_provider_credentials
                       WHERE workspace_id=%s AND provider_key=%s""",
                    (provider_workspace_id, provider),
                )
                row = cursor.fetchone()
                if row is None:
                    raise VoiceProviderCredentialError("Voice provider is not configured.")
                cursor.execute(
                    """UPDATE vault_private.vault_voice_provider_credentials
                       SET model_key=%s, background_model_key=%s, voice=%s,
                           changed_by_user_id=%s, updated_at=now()
                       WHERE workspace_id=%s AND provider_key=%s""",
                    (
                        model, background_model, selected_voice, principal.user_id,
                        provider_workspace_id, provider,
                    ),
                )

    def set(
        self, principal: LocalPrincipal, *, provider_key: str, api_key: str,
        model_key: str, voice: str, background_model_key: str = "gpt-5.6-sol",
    ) -> None:
        provider = _bounded(provider_key, "providerKey", 120)
        model = _bounded(model_key, "modelKey", 255)
        selected_voice = _bounded(voice, "voice", 120)
        background_model = _bounded(background_model_key, "backgroundModelKey", 255)
        secret = _bounded(api_key, "apiKey", 4096)
        if any(character.isspace() for character in secret):
            raise ValueError("apiKey is malformed")
        with self._connect() as connection:
            with connection.cursor() as cursor:
                self._require_scope(cursor, principal, owner=True)
                provider_workspace_id = self._shared_provider_workspace(cursor)
                nonce = os.urandom(12)
                aad = f"{provider_workspace_id}:{provider}:voice-provider".encode()
                ciphertext = AESGCM(self._master_key.load_or_create()).encrypt(nonce, secret.encode(), aad)
                cursor.execute(
                    """INSERT INTO vault_private.vault_voice_provider_credentials
                         (workspace_id,provider_key,model_key,background_model_key,voice,nonce,ciphertext,changed_by_user_id,auth_method)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'api_key')
                       ON CONFLICT (workspace_id,provider_key) DO UPDATE SET
                         model_key=EXCLUDED.model_key,background_model_key=EXCLUDED.background_model_key,
                         voice=EXCLUDED.voice,nonce=EXCLUDED.nonce,
                         ciphertext=EXCLUDED.ciphertext,changed_by_user_id=EXCLUDED.changed_by_user_id,
                         api_key_configured=true,updated_at=now()""",
                    (provider_workspace_id,provider,model,background_model,selected_voice,nonce,ciphertext,principal.user_id),
                )
                # Connecting an account never switches providers (owner, 2026-11-24: provider
                # changes happen only in AI setup); it becomes the selection only when none exists.
                cursor.execute(
                    """INSERT INTO vault_private.vault_ai_provider_selection
                         (workspace_id,provider_key,changed_by_user_id) VALUES (%s,%s,%s)
                       ON CONFLICT (workspace_id) DO NOTHING""",
                    (principal.workspace_id, provider, principal.user_id),
                )

    def remove(self, principal: LocalPrincipal, provider_key: str = "openai") -> None:
        with self._connect() as connection:
            with connection.cursor() as cursor:
                self._require_scope(cursor, principal, owner=True)
                provider_workspace_id = self._shared_provider_workspace(cursor)
                cursor.execute(
                    "DELETE FROM vault_private.vault_voice_provider_credentials WHERE workspace_id=%s AND provider_key=%s",
                    (provider_workspace_id, provider_key),
                )
                cursor.execute(
                    "DELETE FROM vault_private.vault_ai_provider_selection WHERE workspace_id=%s AND provider_key=%s",
                    (provider_workspace_id, provider_key),
                )

    def selected_provider(self, *, user_id: str, workspace_id: str) -> str:
        principal = type("ScopedPrincipal", (), {"user_id": user_id, "workspace_id": workspace_id})()
        with self._connect() as connection:
            with connection.cursor() as cursor:
                self._require_scope(cursor, principal, owner=False)  # type: ignore[arg-type]
                cursor.execute(
                    "SELECT provider_key FROM vault_private.vault_ai_provider_selection WHERE workspace_id=%s",
                    (workspace_id,),
                )
                row = cursor.fetchone()
        return str(row[0]) if row else "openai"

    def select_provider(self, principal: LocalPrincipal, provider_key: str) -> None:
        provider = _bounded(provider_key, "providerKey", 120)
        with self._connect() as connection:
            with connection.cursor() as cursor:
                self._require_scope(cursor, principal, owner=False)
                provider_workspace_id, _mode = self._provider_workspace(cursor, principal, provider)
                cursor.execute(
                    "SELECT 1 FROM vault_private.vault_voice_provider_credentials WHERE workspace_id=%s AND provider_key=%s",
                    (provider_workspace_id, provider),
                )
                if cursor.fetchone() is None:
                    raise VoiceProviderCredentialError("Selected AI provider is not configured.")
                cursor.execute(
                    """INSERT INTO vault_private.vault_ai_provider_selection
                         (workspace_id,provider_key,changed_by_user_id) VALUES (%s,%s,%s)
                       ON CONFLICT (workspace_id) DO UPDATE SET provider_key=EXCLUDED.provider_key,
                         changed_by_user_id=EXCLUDED.changed_by_user_id,updated_at=now()""",
                    (principal.workspace_id, provider, principal.user_id),
                )

    def resolve(
        self, principal: LocalPrincipal, provider_key: str, capability: str | None = None,
        *, auth_method: str | None = None,
    ) -> ProviderCredential:
        """The provider's credential for its selected sign-in method, or for ``auth_method`` when a
        job assignment names one (an API key and a sign-in can both stay connected)."""
        if auth_method == "api_key" and capability not in API_KEY_CAPABILITIES:
            return self.resolve_api_key(principal, provider_key)
        if provider_key == "openai" and capability in API_KEY_CAPABILITIES:
            try:
                return self.resolve_api_key(principal, provider_key)
            except VoiceProviderCredentialError as exc:
                label = str(capability).replace("_", " ").capitalize()
                raise VoiceProviderCredentialError(
                    f"{label} needs an OpenAI API key. Add one in Connections.") from exc
        with self._connect() as connection:
            with connection.cursor() as cursor:
                self._require_scope(cursor, principal, owner=False)
                provider_workspace_id, _mode = self._provider_workspace(cursor, principal, provider_key)
                cursor.execute(
                    """SELECT c.nonce,c.ciphertext,c.auth_method,o.nonce,o.ciphertext
                       FROM vault_private.vault_voice_provider_credentials c
                       LEFT JOIN vault_private.vault_ai_oauth_credentials o
                         ON o.workspace_id=c.workspace_id AND o.provider_key=c.provider_key
                       WHERE c.workspace_id=%s AND c.provider_key=%s""",
                    (provider_workspace_id, provider_key),
                )
                row = cursor.fetchone()
                custom_base_url, custom_settings = (
                    self._custom_base_url_for(cursor, provider_workspace_id, provider_key) if row else (None, None))
        if row is None:
            raise VoiceProviderCredentialError("Voice provider is not configured.")
        aad = f"{provider_workspace_id}:{provider_key}:voice-provider".encode()
        auth_method = auth_method or str(row[2])
        selected_nonce, selected_ciphertext = (row[3], row[4]) if auth_method != "api_key" else (row[0], row[1])
        if selected_nonce is None or selected_ciphertext is None:
            raise VoiceProviderCredentialError("Selected OAuth connection is unavailable.")
        try:
            value = AESGCM(self._master_key.load_or_create()).decrypt(bytes(selected_nonce), bytes(selected_ciphertext), aad).decode()
        except Exception as exc:
            raise VoiceProviderCredentialError("Voice provider credential cannot be decrypted.") from exc
        if auth_method != "api_key":
            payload = json.loads(value)
            refreshed = self._refresh_oauth(provider_key, payload)
            if refreshed != payload:
                self._store_refreshed_oauth(provider_workspace_id, provider_key, refreshed)
            payload = refreshed
            value = str(payload.get("access_token") or "")
            if not value:
                raise VoiceProviderCredentialError("OAuth connection must be reconnected.")
        return ProviderCredential(value, auth_method=auth_method, base_url=custom_base_url, settings=custom_settings)

    def has_api_key(self, principal: LocalPrincipal, provider_key: str) -> bool:
        """Whether an API key is stored for the principal's provider scope (no decryption)."""
        with self._connect() as connection:
            with connection.cursor() as cursor:
                self._require_scope(cursor, principal, owner=False)
                provider_workspace_id, _mode = self._provider_workspace(cursor, principal, provider_key)
                cursor.execute(
                    """SELECT api_key_configured FROM vault_private.vault_voice_provider_credentials
                       WHERE workspace_id=%s AND provider_key=%s""",
                    (provider_workspace_id, provider_key),
                )
                row = cursor.fetchone()
        return bool(row and row[0])

    def resolve_api_key(self, principal: LocalPrincipal, provider_key: str) -> ProviderCredential:
        """Resolve the retained API key even while OAuth is selected."""
        with self._connect() as connection:
            with connection.cursor() as cursor:
                self._require_scope(cursor, principal, owner=False)
                provider_workspace_id, _mode = self._provider_workspace(cursor, principal, provider_key)
                cursor.execute(
                    """SELECT nonce,ciphertext,api_key_configured
                       FROM vault_private.vault_voice_provider_credentials
                       WHERE workspace_id=%s AND provider_key=%s""",
                    (provider_workspace_id, provider_key),
                )
                row = cursor.fetchone()
                custom_base_url, custom_settings = (
                    self._custom_base_url_for(cursor, provider_workspace_id, provider_key)
                    if row is not None and bool(row[2]) else (None, None))
        if row is None or not bool(row[2]):
            raise VoiceProviderCredentialError("Provider API key is not configured.")
        aad = f"{provider_workspace_id}:{provider_key}:voice-provider".encode()
        try:
            value = AESGCM(self._master_key.load_or_create()).decrypt(
                bytes(row[0]), bytes(row[1]), aad,
            ).decode()
        except Exception as exc:
            raise VoiceProviderCredentialError("Provider API key cannot be decrypted.") from exc
        return ProviderCredential(value, auth_method="api_key", base_url=custom_base_url, settings=custom_settings)

    def _store_refreshed_oauth(
        self, workspace_id: str, provider_key: str, payload: dict[str, object],
    ) -> None:
        aad = f"{workspace_id}:{provider_key}:voice-provider".encode()
        nonce = os.urandom(12)
        ciphertext = AESGCM(self._master_key.load_or_create()).encrypt(
            nonce, json.dumps(payload, separators=(",", ":")).encode(), aad,
        )
        with self._connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE vault_private.vault_ai_oauth_credentials SET nonce=%s,ciphertext=%s,updated_at=now() WHERE workspace_id=%s AND provider_key=%s",
                    (nonce, ciphertext, workspace_id, provider_key),
                )

    def set_oauth_tokens(
        self, principal: LocalPrincipal, *, provider_key: str, auth_method: str,
        token_payload: dict[str, object], model_key: str, background_model_key: str, voice: str,
    ) -> None:
        if auth_method not in {"chatgpt_oauth", "gemini_oauth", "xai_oauth"}:
            raise ValueError("OAuth method is invalid")
        serialized = json.dumps(token_payload, separators=(",", ":"))
        provider = _bounded(provider_key, "providerKey", 120)
        with self._connect() as connection:
            with connection.cursor() as cursor:
                self._require_scope(cursor, principal, owner=True)
                provider_workspace_id = self._shared_provider_workspace(cursor)
                nonce = os.urandom(12)
                aad = f"{provider_workspace_id}:{provider}:voice-provider".encode()
                key = self._master_key.load_or_create()
                ciphertext = AESGCM(key).encrypt(nonce, serialized.encode(), aad)
                placeholder_nonce = os.urandom(12)
                placeholder = AESGCM(key).encrypt(placeholder_nonce, b"oauth-managed", aad)
                cursor.execute(
                    """INSERT INTO vault_private.vault_voice_provider_credentials
                         (workspace_id,provider_key,model_key,background_model_key,voice,nonce,ciphertext,changed_by_user_id,auth_method,api_key_configured)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,false)
                       ON CONFLICT (workspace_id,provider_key) DO UPDATE SET
                         auth_method=EXCLUDED.auth_method,
                         changed_by_user_id=EXCLUDED.changed_by_user_id,updated_at=now()""",
                    (provider_workspace_id, provider, model_key, background_model_key, voice,
                     placeholder_nonce, placeholder, principal.user_id, auth_method),
                )
                cursor.execute(
                    """INSERT INTO vault_private.vault_ai_oauth_credentials
                         (workspace_id,provider_key,nonce,ciphertext) VALUES (%s,%s,%s,%s)
                       ON CONFLICT (workspace_id,provider_key) DO UPDATE SET nonce=EXCLUDED.nonce,
                         ciphertext=EXCLUDED.ciphertext,updated_at=now()""",
                    (provider_workspace_id, provider, nonce, ciphertext),
                )
                # Connecting an account never switches providers (owner, 2026-11-24: provider
                # changes happen only in AI setup); it becomes the selection only when none exists.
                cursor.execute(
                    """INSERT INTO vault_private.vault_ai_provider_selection
                         (workspace_id,provider_key,changed_by_user_id) VALUES (%s,%s,%s)
                       ON CONFLICT (workspace_id) DO NOTHING""",
                    (principal.workspace_id, provider, principal.user_id),
                )

    def select_auth_method(self, principal: LocalPrincipal, *, provider_key: str, auth_method: str) -> None:
        if auth_method not in {"api_key", "chatgpt_oauth", "gemini_oauth", "xai_oauth"}:
            raise ValueError("authMethod is invalid")
        with self._connect() as connection:
            with connection.cursor() as cursor:
                self._require_scope(cursor, principal, owner=True)
                workspace_id = self._shared_provider_workspace(cursor)
                cursor.execute(
                    """SELECT api_key_configured,
                              EXISTS(SELECT 1 FROM vault_private.vault_ai_oauth_credentials o
                                     WHERE o.workspace_id=c.workspace_id AND o.provider_key=c.provider_key)
                       FROM vault_private.vault_voice_provider_credentials c
                       WHERE c.workspace_id=%s AND c.provider_key=%s""",
                    (workspace_id, provider_key),
                )
                row = cursor.fetchone()
                if row is None or (auth_method == "api_key" and not bool(row[0])) or (auth_method != "api_key" and not bool(row[1])):
                    raise VoiceProviderCredentialError("Requested provider connection is not configured.")
                cursor.execute(
                    """UPDATE vault_private.vault_voice_provider_credentials
                       SET auth_method=%s,
                           model_key=CASE WHEN %s='api_key' AND model_key='gpt-live-1'
                                          THEN 'gpt-realtime-2.1' ELSE model_key END,
                           voice=CASE WHEN %s='api_key' AND lower(voice)='sol'
                                      THEN 'marin' ELSE voice END,
                           updated_at=now()
                       WHERE workspace_id=%s AND provider_key=%s""",
                    (auth_method, auth_method, auth_method, workspace_id, provider_key),
                )

    def remove_oauth(self, principal: LocalPrincipal, provider_key: str) -> None:
        with self._connect() as connection:
            with connection.cursor() as cursor:
                self._require_scope(cursor, principal, owner=True)
                workspace_id = self._shared_provider_workspace(cursor)
                cursor.execute(
                    "SELECT api_key_configured FROM vault_private.vault_voice_provider_credentials WHERE workspace_id=%s AND provider_key=%s",
                    (workspace_id, provider_key),
                )
                row = cursor.fetchone()
                cursor.execute(
                    "DELETE FROM vault_private.vault_ai_oauth_credentials WHERE workspace_id=%s AND provider_key=%s",
                    (workspace_id, provider_key),
                )
                if row is not None and bool(row[0]):
                    cursor.execute(
                        """UPDATE vault_private.vault_voice_provider_credentials
                           SET auth_method='api_key',
                               model_key=CASE WHEN model_key='gpt-live-1' THEN 'gpt-realtime-2.1' ELSE model_key END,
                               voice=CASE WHEN lower(voice)='sol' THEN 'marin' ELSE voice END,
                               updated_at=now() WHERE workspace_id=%s AND provider_key=%s""",
                        (workspace_id, provider_key),
                    )
                elif row is not None:
                    cursor.execute(
                        "DELETE FROM vault_private.vault_voice_provider_credentials WHERE workspace_id=%s AND provider_key=%s",
                        (workspace_id, provider_key),
                    )

    def _refresh_oauth(self, provider_key: str, payload: dict[str, object]) -> dict[str, object]:
        expires_at = int(payload.get("_resono_expires_at") or 0)
        skew = 3600 if provider_key == "xai" else 300
        if expires_at > int(time.time()) + skew:
            return payload
        refresh_token = payload.get("refresh_token")
        if not isinstance(refresh_token, str) or not refresh_token:
            return payload
        import httpx
        if provider_key == "openai":
            response = httpx.post("https://auth.openai.com/oauth/token", json={
                "grant_type": "refresh_token", "client_id": "app_EMoamEEZ73f0CkXaXp7hrann",
                "refresh_token": refresh_token,
            }, headers={"Accept": "application/json"}, timeout=30.0)
        elif provider_key == "gemini" and self._google_oauth_client_id and self._google_oauth_client_secret:
            response = httpx.post("https://oauth2.googleapis.com/token", data={
                "grant_type": "refresh_token", "client_id": self._google_oauth_client_id,
                "client_secret": self._google_oauth_client_secret, "refresh_token": refresh_token,
            }, timeout=30.0)
        elif provider_key == "xai":
            endpoint = payload.get("_resono_token_endpoint")
            if not isinstance(endpoint, str) or not _trusted_xai_refresh_endpoint(endpoint):
                endpoint = "https://auth.x.ai/oauth2/token"
            response = httpx.post(endpoint, data={
                "grant_type": "refresh_token", "client_id": "b1a00492-073a-47ea-816f-4c329264a828",
                "refresh_token": refresh_token,
            }, headers={"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"}, timeout=30.0)
        else:
            return payload
        response.raise_for_status()
        refreshed = response.json()
        if not isinstance(refreshed, dict):
            return payload
        refreshed.setdefault("refresh_token", refresh_token)
        if isinstance(refreshed.get("expires_in"), int):
            refreshed["_resono_expires_at"] = int(time.time()) + int(refreshed["expires_in"])
        token_endpoint = payload.get("_resono_token_endpoint")
        if isinstance(token_endpoint, str):
            refreshed["_resono_token_endpoint"] = token_endpoint
        return refreshed

    def background_access(
        self, *, user_id: str, workspace_id: str, provider_key: str | None = None,
        capability: str | None = None,
    ) -> tuple[ProviderCredential, str]:
        provider_key = provider_key or self.selected_provider(user_id=user_id, workspace_id=workspace_id)
        principal = type("ScopedPrincipal", (), {"user_id": user_id, "workspace_id": workspace_id})()
        credential = self.resolve(principal, provider_key, capability)  # type: ignore[arg-type]
        with self._connect() as connection:
            with connection.cursor() as cursor:
                self._require_scope(cursor, principal, owner=False)  # type: ignore[arg-type]
                provider_workspace_id, _mode = self._provider_workspace(cursor, principal, provider_key)  # type: ignore[arg-type]
                cursor.execute(
                    """SELECT background_model_key FROM vault_private.vault_voice_provider_credentials
                       WHERE workspace_id=%s AND provider_key=%s""",
                    (provider_workspace_id,provider_key),
                )
                row = cursor.fetchone()
        if row is None:
            raise VoiceProviderCredentialError("Background model is not configured.")
        return credential, str(row[0])

    # ---- Text-only accounts: catalog, custom and local servers (PROV-REGISTRY) ----------------

    def connect_text_account(
        self, principal: LocalPrincipal, *, provider_key: str, model_key: str,
        api_key: str | None = None, base_url: str | None = None,
        display_name: str | None = None, kind: str | None = None,
        settings: dict[str, object] | None = None,
    ) -> None:
        """Add or update a text-only account. The current provider selection and job assignments
        are unchanged (the wizard's Finish sets those).

        - catalog provider with an OpenAI-compatible address (Groq, OpenRouter, Mistral...): a key
        - any-llm cloud account (Anthropic, Amazon Bedrock, Google Vertex, Azure OpenAI): a key or
          service account JSON, plus its settings or resource address (kind "cloud")
        - custom or local OpenAI-compatible server: its address; a local server may have no key
          (a placeholder is stored, such servers ignore it)
        """
        from app.vault_runtime.providers import SIGN_IN_PROVIDERS
        from app.vault_runtime.providers import any_llm_adapter
        from app.vault_runtime.providers.catalog import compat_base_url
        provider = _bounded(provider_key, "providerKey", 63)
        if provider in SIGN_IN_PROVIDERS or provider in {"same", "off"} or not _PROVIDER_KEY.fullmatch(provider):
            raise ValueError("providerKey is invalid")
        model = _bounded(model_key, "modelKey", 255)
        if kind not in {None, "custom", "local", "cloud"}:
            raise ValueError("kind is invalid")
        name = _bounded(display_name or provider, "displayName", 120)
        stored_settings: dict[str, str] = {}
        cloud = any_llm_adapter.spec(provider)
        if cloud is not None:
            if kind not in {None, "cloud"}:
                raise ValueError("This provider is a cloud account, not a custom server.")
            if not api_key:
                raise ValueError(f"{cloud.secret_label} is required")
            secret = any_llm_adapter.validate_secret(provider, api_key)
            stored_settings = any_llm_adapter.validate_settings(provider, settings)
            address = any_llm_adapter.validate_address(provider, base_url)
            kind = "cloud" if (stored_settings or address) else None
        else:
            if kind == "cloud" or settings:
                raise ValueError("Only Anthropic, Amazon Bedrock, Google Vertex and Azure take cloud settings.")
            address = _custom_base_url(base_url, local=kind == "local") if base_url else None
            if address is None and compat_base_url(provider) is None:
                raise ValueError("This provider needs a server address.")
            if address is not None and kind is None:
                raise ValueError("kind is required with a server address")
            if address is None:
                kind = None
            if api_key:
                secret = _bounded(api_key, "apiKey", 4096)
                if any(character.isspace() for character in secret):
                    raise ValueError("apiKey is malformed")
            elif kind == "local":
                secret = "local-no-key"
            else:
                raise ValueError("apiKey is required")
        with self._connect() as connection:
            with connection.cursor() as cursor:
                self._require_scope(cursor, principal, owner=True)
                workspace_id = self._shared_provider_workspace(cursor)
                nonce = os.urandom(12)
                aad = f"{workspace_id}:{provider}:voice-provider".encode()
                ciphertext = AESGCM(self._master_key.load_or_create()).encrypt(nonce, secret.encode(), aad)
                cursor.execute(
                    """INSERT INTO vault_private.vault_voice_provider_credentials
                         (workspace_id,provider_key,model_key,background_model_key,voice,nonce,ciphertext,changed_by_user_id,auth_method)
                       VALUES (%s,%s,%s,%s,'none',%s,%s,%s,'api_key')
                       ON CONFLICT (workspace_id,provider_key) DO UPDATE SET
                         model_key=EXCLUDED.model_key,background_model_key=EXCLUDED.background_model_key,
                         nonce=EXCLUDED.nonce,ciphertext=EXCLUDED.ciphertext,
                         changed_by_user_id=EXCLUDED.changed_by_user_id,auth_method='api_key',
                         api_key_configured=true,updated_at=now()""",
                    (workspace_id, provider, model, model, nonce, ciphertext, principal.user_id),
                )
                if kind is None:
                    cursor.execute(
                        "DELETE FROM vault_private.vault_ai_custom_endpoints WHERE workspace_id=%s AND provider_key=%s",
                        (workspace_id, provider))
                else:
                    cursor.execute(
                        """INSERT INTO vault_private.vault_ai_custom_endpoints
                             (workspace_id,provider_key,display_name,base_url,kind,settings_json,changed_by_user_id)
                           VALUES (%s,%s,%s,%s,%s,%s::jsonb,%s)
                           ON CONFLICT (workspace_id,provider_key) DO UPDATE SET
                             display_name=EXCLUDED.display_name,base_url=EXCLUDED.base_url,kind=EXCLUDED.kind,
                             settings_json=EXCLUDED.settings_json,
                             changed_by_user_id=EXCLUDED.changed_by_user_id,updated_at=now()""",
                        (workspace_id, provider, name, address, kind,
                         json.dumps(stored_settings, separators=(",", ":"), sort_keys=True), principal.user_id),
                    )

    def accounts(self, principal: LocalPrincipal) -> list[dict[str, object]]:
        """Every connected AI account this person can use (shared, or their own personal key),
        without secrets: AI setup's "Your accounts" page."""
        with self._connect() as connection:
            with connection.cursor() as cursor:
                self._require_scope(cursor, principal, owner=False)
                shared = self._shared_provider_workspace(cursor)
                cursor.execute(
                    "SELECT provider_key FROM vault_private.vault_voice_provider_access WHERE user_id=%s AND access_mode='individual'",
                    (principal.user_id,))
                personal = {str(row[0]) for row in cursor.fetchall()}
                own = self._user_workspace(cursor, principal.user_id) if personal else None
                cursor.execute(
                    """SELECT c.workspace_id, c.provider_key, c.auth_method, c.api_key_configured,
                              EXISTS(SELECT 1 FROM vault_private.vault_ai_oauth_credentials o
                                     WHERE o.workspace_id=c.workspace_id AND o.provider_key=c.provider_key),
                              c.model_key, c.background_model_key, e.display_name, e.base_url, e.kind, e.settings_json
                       FROM vault_private.vault_voice_provider_credentials c
                       LEFT JOIN vault_private.vault_ai_custom_endpoints e
                         ON e.workspace_id=c.workspace_id AND e.provider_key=c.provider_key
                       WHERE c.workspace_id = ANY(%s) ORDER BY c.provider_key""",
                    ([shared] + ([own] if own else []),))
                rows = cursor.fetchall()
        items = []
        for row in rows:
            key = str(row[1])
            mine = own is not None and str(row[0]) == own
            if (key in personal) != mine:
                continue   # A personal key replaces the shared one for this person, never both.
            items.append({
                "providerKey": key, "access": "personal" if mine else "shared",
                "authMethod": str(row[2]), "apiKeyConnected": bool(row[3]), "oauthConnected": bool(row[4]),
                "voiceModelKey": str(row[5]) if str(row[5]) != str(row[6]) else None,
                "modelKey": str(row[6]), "displayName": row[7], "baseUrl": row[8], "kind": row[9],
                "settings": dict(row[10] or {}),
            })
        return items

    def custom_endpoints(self, principal: LocalPrincipal) -> list[dict[str, object]]:
        """Custom and local servers in the principal's shared provider workspace (no secrets)."""
        with self._connect() as connection:
            with connection.cursor() as cursor:
                self._require_scope(cursor, principal, owner=False)
                workspace_id = self._shared_provider_workspace(cursor)
                cursor.execute(
                    """SELECT provider_key,display_name,base_url,kind,settings_json FROM vault_private.vault_ai_custom_endpoints
                       WHERE workspace_id=%s ORDER BY display_name,provider_key""", (workspace_id,))
                rows = cursor.fetchall()
        return [{"providerKey": str(row[0]), "displayName": str(row[1]),
                 "baseUrl": str(row[2]) if row[2] is not None else None,
                 "kind": str(row[3]), "settings": dict(row[4] or {})} for row in rows]

    def remove_text_account(self, principal: LocalPrincipal, provider_key: str) -> None:
        """Remove a text-only account and its address. Jobs that used it return to today's
        behaviour (their rows are removed) instead of failing on a missing account."""
        from app.vault_runtime.providers import SIGN_IN_PROVIDERS
        if provider_key in SIGN_IN_PROVIDERS:
            raise ValueError("Use the provider's own sign-out for this account.")
        with self._connect() as connection:
            with connection.cursor() as cursor:
                self._require_scope(cursor, principal, owner=True)
                workspace_id = self._shared_provider_workspace(cursor)
                for table in ("vault_ai_custom_endpoints", "vault_voice_provider_credentials"):
                    cursor.execute(
                        f"DELETE FROM vault_private.{table} WHERE workspace_id=%s AND provider_key=%s",
                        (workspace_id, provider_key))
                # Selections and job rows live in each person's own workspace.
                for table in ("vault_ai_provider_selection", "vault_ai_job_assignments"):
                    cursor.execute(f"DELETE FROM vault_private.{table} WHERE provider_key=%s", (provider_key,))

    def _custom_base_url_for(self, cursor: Any, workspace_id: str, provider_key: str) -> tuple[str | None, dict[str, str] | None]:
        """(address, settings) saved for a text-only account; (None, None) for everything else."""
        from app.vault_runtime.providers import SIGN_IN_PROVIDERS
        if provider_key in SIGN_IN_PROVIDERS:
            return None, None
        cursor.execute(
            "SELECT base_url, settings_json FROM vault_private.vault_ai_custom_endpoints WHERE workspace_id=%s AND provider_key=%s",
            (workspace_id, provider_key))
        row = cursor.fetchone()
        if row is None:
            return None, None
        settings = {str(key): str(value) for key, value in dict(row[1] or {}).items()}
        return (str(row[0]) if row[0] is not None else None), (settings or None)

    # ---- AI jobs (PROV-REGISTRY) --------------------------------------------------------------

    def job_assignments(self, principal: LocalPrincipal) -> dict[str, dict[str, object] | None]:
        """Every job's saved choice for this person (None: today's behaviour)."""
        from app.vault_runtime.providers.jobs import JOBS
        with self._connect() as connection:
            with connection.cursor() as cursor:
                self._require_scope(cursor, principal, owner=False)
                cursor.execute(
                    """SELECT job, provider_key, auth_method, model_key FROM vault_private.vault_ai_job_assignments
                       WHERE workspace_id=%s""", (principal.workspace_id,))
                rows = {str(row[0]): {"providerKey": str(row[1]), "authMethod": row[2], "modelKey": row[3]}
                        for row in cursor.fetchall()}
        return {job: rows.get(job) for job in JOBS}

    def job_assignment(self, *, user_id: str, workspace_id: str, job: str) -> dict[str, object] | None:
        """The saved account and model for one job, or None (today's behaviour applies)."""
        principal = type("ScopedPrincipal", (), {"user_id": user_id, "workspace_id": workspace_id})()
        with self._connect() as connection:
            with connection.cursor() as cursor:
                self._require_scope(cursor, principal, owner=False)  # type: ignore[arg-type]
                cursor.execute(
                    """SELECT provider_key, auth_method, model_key FROM vault_private.vault_ai_job_assignments
                       WHERE workspace_id=%s AND job=%s""",
                    (workspace_id, job),
                )
                row = cursor.fetchone()
        if row is None:
            return None
        return {"providerKey": str(row[0]), "authMethod": row[1], "modelKey": row[2]}

    def job_access(
        self, *, user_id: str, workspace_id: str, job: str, capability: str | None = None,
    ) -> "JobAccess":
        """Account, credential and model for a job. Background work with no assignment of its own
        follows the main assistant; a job with no assignment uses today's selected provider and its
        background model, so nothing changes until AI setup saves assignments."""
        from app.vault_runtime.providers.jobs import JOBS, JobAccess, JobOffError
        if job not in JOBS:
            raise ValueError("Unknown AI job.")
        assignment = self.job_assignment(user_id=user_id, workspace_id=workspace_id, job=job)
        if assignment is None and job in {"background", "web_search"}:
            assignment = self.job_assignment(user_id=user_id, workspace_id=workspace_id, job="assistant")
        if assignment is not None and assignment["providerKey"] == "same" and job != "assistant":
            # "Same as main assistant": the assistant's account; this job's own model when one is
            # saved (voice and routing need their own kind of model), else the assistant's model.
            main = self.job_assignment(user_id=user_id, workspace_id=workspace_id, job="assistant")
            own_model = assignment.get("modelKey")
            assignment = dict(main) if main else None
            if assignment is not None and own_model:
                assignment["modelKey"] = own_model
            elif assignment is None and own_model:
                assignment = {"providerKey": self.selected_provider(user_id=user_id, workspace_id=workspace_id),
                              "authMethod": None, "modelKey": own_model}
        if assignment is not None and assignment["providerKey"] == "off":
            raise JobOffError(f"The {job.replace('_', ' ')} job is turned off in AI setup.")
        provider_key = str(assignment["providerKey"]) if assignment else self.selected_provider(
            user_id=user_id, workspace_id=workspace_id)
        auth_method = assignment.get("authMethod") if assignment else None
        principal = type("ScopedPrincipal", (), {"user_id": user_id, "workspace_id": workspace_id})()
        credential = self.resolve(principal, provider_key, capability, auth_method=auth_method)  # type: ignore[arg-type]
        model = assignment.get("modelKey") if assignment else None
        if not model and job == "voice":
            # A voice call needs the account's voice model, never its text model.
            model = self._saved_voice_model(principal, provider_key)
        if not model:
            _credential, model = self.background_access(
                user_id=user_id, workspace_id=workspace_id, provider_key=provider_key, capability=capability)
        return JobAccess(job=job, provider_key=provider_key, credential=credential, model=str(model),
                         assigned=assignment is not None)

    def _saved_voice_model(self, principal: Any, provider_key: str) -> str:
        with self._connect() as connection:
            with connection.cursor() as cursor:
                self._require_scope(cursor, principal, owner=False)
                provider_workspace_id, _mode = self._provider_workspace(cursor, principal, provider_key)
                cursor.execute(
                    """SELECT model_key FROM vault_private.vault_voice_provider_credentials
                       WHERE workspace_id=%s AND provider_key=%s""", (provider_workspace_id, provider_key))
                row = cursor.fetchone()
        if row is None:
            raise VoiceProviderCredentialError("Voice model is not configured.")
        return str(row[0])

    def transcription_enabled(self, principal: Any) -> bool:
        """Live transcription runs on an OpenAI API key (the only transcription adapter). With no
        saved choice it is on whenever that key exists, as today; AI setup can turn it off."""
        assignment = self.job_assignment(user_id=principal.user_id, workspace_id=principal.workspace_id,
                                         job="transcription")
        if assignment is not None and assignment["providerKey"] == "off":
            return False
        return self.has_api_key(principal, "openai")

    def save_job_assignments(self, principal: LocalPrincipal, assignments: dict[str, dict[str, object] | None]) -> None:
        """Write every job's choice at once (the wizard's Finish). ``None`` removes a job's row,
        which returns it to today's behaviour; ``{"providerKey": "off"}`` turns it off."""
        from app.vault_runtime.providers.jobs import JOBS
        with self._connect() as connection:
            with connection.cursor() as cursor:
                self._require_scope(cursor, principal, owner=False)
                for job, value in assignments.items():
                    if job not in JOBS:
                        raise ValueError(f"Unknown AI job: {job}")
                    if value is None:
                        cursor.execute(
                            "DELETE FROM vault_private.vault_ai_job_assignments WHERE workspace_id=%s AND job=%s",
                            (principal.workspace_id, job))
                        continue
                    provider = _bounded(str(value.get("providerKey") or ""), "providerKey", 120)
                    if provider == "same" and job == "assistant":
                        raise ValueError("The main assistant cannot follow itself.")
                    auth = value.get("authMethod")
                    model = value.get("modelKey")
                    allowed = _JOB_PROVIDERS.get(job)
                    if allowed is not None and provider not in allowed:
                        raise ValueError(_JOB_PROVIDER_ERRORS[job])
                    if provider not in {"off", "same", "builtin"}:
                        provider_workspace_id, _mode = self._provider_workspace(cursor, principal, provider)
                        cursor.execute(
                            """SELECT 1 FROM vault_private.vault_voice_provider_credentials
                               WHERE workspace_id=%s AND provider_key=%s""", (provider_workspace_id, provider))
                        if cursor.fetchone() is None:
                            raise VoiceProviderCredentialError(f"No {provider} account is connected for the {job} job.")
                    cursor.execute(
                        """INSERT INTO vault_private.vault_ai_job_assignments
                             (workspace_id, job, provider_key, auth_method, model_key, changed_by_user_id)
                           VALUES (%s,%s,%s,%s,%s,%s)
                           ON CONFLICT (workspace_id, job) DO UPDATE SET provider_key=EXCLUDED.provider_key,
                             auth_method=EXCLUDED.auth_method, model_key=EXCLUDED.model_key,
                             changed_by_user_id=EXCLUDED.changed_by_user_id, updated_at=now()""",
                        (principal.workspace_id, job, provider, auth if provider not in {"off", "same", "builtin"} else None,
                         (str(model)[:200] if model else None) if provider not in {"off", "builtin"} else None,
                         principal.user_id),
                    )
                # "Same as main assistant" only where the assistant's account can do the job; checked
                # after every row is written, so the whole save is refused (rolled back) otherwise.
                cursor.execute(
                    """SELECT job, provider_key FROM vault_private.vault_ai_job_assignments
                       WHERE workspace_id=%s AND job IN ('assistant','voice','web_search')""", (principal.workspace_id,))
                saved = {str(row[0]): str(row[1]) for row in cursor.fetchall()}
                main = saved.get("assistant")
                for job in ("voice", "web_search"):
                    if saved.get(job) == "same" and main is not None and main not in _JOB_PROVIDERS[job]:
                        raise ValueError(_JOB_PROVIDER_ERRORS[job] + " The main assistant's account cannot do it.")


_PROVIDER_KEY = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
# Jobs that only some adapters can do. Voice needs a realtime adapter, live transcription the
# OpenAI transcription adapter, web search a provider web tool; memory search stays built in
# (the stored memory vectors are the built-in model's).
_JOB_PROVIDERS = {
    "voice": frozenset({"openai", "xai", "gemini", "same", "off"}),
    "transcription": frozenset({"openai", "off"}),
    "web_search": frozenset({"openai", "xai", "gemini", "same", "off"}),
    "embeddings": frozenset({"builtin"}),
}
_JOB_PROVIDER_ERRORS = {
    "voice": "Voice needs an OpenAI, xAI or Gemini account.",
    "transcription": "Live transcription needs an OpenAI API key.",
    "web_search": "Web search needs an OpenAI, ChatGPT, xAI or Gemini account.",
    "embeddings": "Memory search uses Vault's built-in model.",
}
_LOCAL_SUFFIXES = (".local", ".internal", ".lan", ".home.arpa")


def _private_host(host: str) -> bool:
    if host in {"localhost", "host.docker.internal"} or host.endswith(_LOCAL_SUFFIXES):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or address.is_private or address.is_link_local


def _custom_base_url(url: str, *, local: bool) -> str:
    """An OpenAI-compatible server address: http(s), a host, no credentials, query or fragment.
    Plain http is allowed only for a server on this machine or the home network."""
    value = _bounded(url, "baseUrl", 500)
    parsed = urlsplit(value)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in {"http", "https"} or not host or parsed.username or parsed.password \
            or parsed.query or parsed.fragment:
        raise ValueError("baseUrl is invalid")
    try:
        parsed.port
    except ValueError as exc:
        raise ValueError("baseUrl is invalid") from exc
    if parsed.scheme == "http" and not _private_host(host):
        raise ValueError("baseUrl must use https unless the server is on this machine or network")
    if local and not _private_host(host):
        raise ValueError("A local server must be on this machine or network")
    return value.rstrip("/")


def _trusted_xai_refresh_endpoint(url: str) -> bool:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and bool(host) and (host == "x.ai" or host.endswith(".x.ai"))


def _bounded(value: str, name: str, maximum: int) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip() or len(value) > maximum:
        raise ValueError(f"{name} is invalid")
    return value
