"""AI providers: catalog, keys, preferences, account access and OAuth sign-in."""
from __future__ import annotations

from typing import Mapping
from urllib.parse import SplitResult, parse_qs

from app.vault_runtime.voice.openai_realtime import uses_subscription_live_transport
from .common import (
    LocalApiResponse,
    _csrf_token,
    _json_object,
    _optional_text,
    _required_text,
    _session_token,
)


class ProviderRoutes:
    """VaultLocalApiApp routes: ai providers: catalog, keys, preferences, account access and oauth sign-in."""

    def _handle_ai_setup(self, *, method, path, query, headers, body, principal, credentials) -> LocalApiResponse:
        """AI setup (PROV-CHECKS, PROV-WIZARD): accounts, catalog, local servers, checks and the
        one Finish write of every job's choice. Reads need a session; writes also need CSRF, and
        adding or removing an account needs the master account (the store enforces it)."""
        from app.vault_runtime.providers import catalog, local_servers
        identity = self._identity_service
        sub = path.removeprefix("/providers/ai-setup").strip("/")
        params = parse_qs(query, keep_blank_values=True)
        if method != "GET":
            identity.require_csrf(principal=principal, csrf_token=_csrf_token(headers))
        if sub == "" and method == "GET":
            checks = self._model_checks.results(principal) if self._model_checks is not None else []
            return LocalApiResponse(200, {
                "accounts": credentials.accounts(principal),
                "jobs": credentials.job_assignments(principal),
                "effective": self._effective_jobs(principal, credentials),
                "selectedProviderKey": credentials.selected_provider(
                    user_id=principal.user_id, workspace_id=principal.workspace_id),
                "checks": checks, "catalogFetched": catalog.fetched(),
            })
        if sub == "catalog" and method == "GET":
            text = params.get("q", [""])[0][:100]
            items = catalog.search(text, limit=30) if text.strip() else tuple(
                item for item in catalog.providers() if item.adapter in {"sign_in", "any_llm"})
            return LocalApiResponse(200, {"items": [item.summary() for item in items]})
        if sub == "models" and method == "GET":
            provider_key = _required_text({"providerKey": params.get("providerKey", [""])[0]}, "providerKey")
            try:
                credential = credentials.resolve(principal, provider_key)
            except Exception:
                credential = None   # Not connected yet: the catalog's list.
            return LocalApiResponse(200, {"items": local_servers.model_list(provider_key, credential)})
        if sub == "local" and method == "GET":
            return LocalApiResponse(200, {"items": [item.summary() for item in local_servers.discover()]})
        if sub == "local/describe" and method == "POST":
            from app.vault_runtime.voice.credentials import _custom_base_url
            payload = _json_object(body)
            address = _custom_base_url(_required_text(payload, "baseUrl"), local=payload.get("kind") == "local")
            server = local_servers.describe(address, api_key=_optional_text(payload, "apiKey"))
            if server is None:
                return LocalApiResponse(404, {"error": {"code": "server_unreachable",
                                                        "message": "No model server answered at this address."}})
            return LocalApiResponse(200, server.summary())
        if sub == "accounts" and method == "POST":
            payload = _json_object(body)
            settings = payload.get("settings")
            if settings is not None and not isinstance(settings, dict):
                raise ValueError("settings is invalid")
            provider_key = _required_text(payload, "providerKey")
            descriptor = next((item for item in (self._voice_coordinator.provider_descriptors()
                               if self._voice_coordinator is not None else ())
                               if item.provider_key == provider_key), None)
            if descriptor is not None:
                # An API key for a sign-in provider (OpenAI, Gemini, xAI): its own route keeps the
                # voice model and voice; connecting never switches providers.
                credentials.set(principal, provider_key=provider_key, api_key=_required_text(payload, "apiKey"),
                                model_key=_optional_text(payload, "voiceModelKey") or descriptor.default_voice_model,
                                voice=descriptor.default_voice,
                                background_model_key=_optional_text(payload, "modelKey") or descriptor.default_text_model)
                return LocalApiResponse(200, {"accounts": credentials.accounts(principal)})
            credentials.connect_text_account(
                principal, provider_key=provider_key,
                model_key=_required_text(payload, "modelKey"), api_key=_optional_text(payload, "apiKey"),
                base_url=_optional_text(payload, "baseUrl"), display_name=_optional_text(payload, "displayName"),
                kind=_optional_text(payload, "kind"), settings=settings)
            return LocalApiResponse(200, {"accounts": credentials.accounts(principal)})
        if sub.startswith("accounts/") and method == "DELETE":
            credentials.remove_text_account(principal, sub.removeprefix("accounts/"))
            return LocalApiResponse(200, {"accounts": credentials.accounts(principal)})
        if sub == "checks" and method == "POST":
            if self._model_checks is None:
                raise RuntimeError("Model checks are unavailable.")
            payload = _json_object(body)
            result = self._model_checks.check(
                principal, job=_required_text(payload, "job"), provider_key=_required_text(payload, "providerKey"),
                model_key=_optional_text(payload, "modelKey") or "", auth_method=_optional_text(payload, "authMethod"),
                force=payload.get("force") is True)
            return LocalApiResponse(200, result.summary())
        if sub == "jobs" and method == "PUT":
            payload = _json_object(body)
            assignments = payload.get("jobs")
            if not isinstance(assignments, dict):
                raise ValueError("jobs is invalid")
            credentials.save_job_assignments(principal, {
                str(job): (dict(value) if isinstance(value, dict) else None) for job, value in assignments.items()})
            return LocalApiResponse(200, {"jobs": credentials.job_assignments(principal)})
        return LocalApiResponse(404, {"error": {"code": "not_found", "message": "Not found."}})

    @staticmethod
    def _effective_jobs(principal, credentials) -> dict[str, dict[str, object]]:
        """What each job runs on right now (saved choice or today's behaviour), without secrets."""
        from app.vault_runtime.providers.jobs import JOBS, JobOffError
        result: dict[str, dict[str, object]] = {}
        for job in JOBS:
            if job == "embeddings":
                result[job] = {"providerKey": "builtin", "modelKey": None, "assigned": False}
                continue
            if job == "transcription":
                result[job] = {"providerKey": "openai", "authMethod": "api_key", "modelKey": "gpt-live-transcribe",
                               "on": bool(credentials.transcription_enabled(principal))}
                continue
            try:
                access = credentials.job_access(user_id=principal.user_id, workspace_id=principal.workspace_id,
                                                job=job, capability="decisions" if job == "routing" else None)
                result[job] = {"providerKey": access.provider_key, "authMethod": access.auth_method,
                               "modelKey": access.model, "assigned": access.assigned}
            except JobOffError:
                result[job] = {"off": True}
            except Exception:
                result[job] = {"unavailable": True}
        if credentials.job_assignment(user_id=principal.user_id, workspace_id=principal.workspace_id,
                                      job="routing") is None:
            # Today's faster tool choice is OpenAI Decisions on the API key, not the chat model.
            from app.vault_runtime.genui.presentation import MODEL as DECISIONS_MODEL
            result["routing"] = ({"providerKey": "openai", "authMethod": "api_key", "modelKey": DECISIONS_MODEL,
                                  "assigned": False}
                                 if credentials.has_api_key(principal, "openai") else {"off": True, "assigned": False})
        return result

    def _voice_choice(self, principal) -> dict[str, object] | None:
        """The account and model a voice call uses (the Voice job). None when AI setup saved no
        Voice choice: the browser then uses the selected provider as before."""
        store = self._voice_provider_credentials
        if store is None or not callable(getattr(type(store), "job_access", None)):
            return None
        try:
            access = store.job_access(user_id=principal.user_id, workspace_id=principal.workspace_id, job="voice")
        except Exception as exc:
            from app.vault_runtime.providers.jobs import JobOffError
            return {"off": True} if isinstance(exc, JobOffError) else None
        if not access.assigned:
            return None
        live = uses_subscription_live_transport(auth_method=access.auth_method, model_key=access.model)
        return {"providerKey": access.provider_key, "modelKey": access.model, "authMethod": access.auth_method,
                "negotiatedDataChannel": live, "dataChannelId": 0 if live else None}

    def _route_providers(
        self, *, method: str, path: str, target_parts: SplitResult, headers: Mapping[str, str], body: bytes,
    ) -> LocalApiResponse:
        try:
            return self._handle_providers(
                method=method.upper(), path=path, query=target_parts.query,
                headers=headers, body=body,
            )
        except Exception as exc:
            code = getattr(exc, "code", "provider_request_failed")
            return LocalApiResponse(
                400 if isinstance(exc, ValueError) else 403,
                {"error": {"code": code, "message": str(exc)}},
            )

    def _handle_providers(
        self, *, method: str, path: str, query: str, headers: Mapping[str, str], body: bytes,
    ) -> LocalApiResponse:
        identity = self._identity_service
        credentials = self._voice_provider_credentials
        if identity is None or credentials is None:
            raise RuntimeError("Local Voice provider management is unavailable.")
        oauth = self._provider_oauth
        if path == "/providers/gemini/oauth/callback" and method == "GET":
            if oauth is None: raise RuntimeError("Provider OAuth is unavailable.")
            values = parse_qs(query, keep_blank_values=True)
            state = values.get("state", [""])[0]
            code = values.get("code", [""])[0]
            oauth.complete_gemini(state=state, code=code)
            return LocalApiResponse(303, {"status": "connected"}, (("Location", "/browser-voice.html?providerOAuth=gemini"),))
        principal = identity.authenticate(session_token=_session_token(headers))
        if path == "/providers/openai/oauth/start" and method == "POST":
            if oauth is None: raise RuntimeError("Provider OAuth is unavailable.")
            identity.require_csrf(principal=principal, csrf_token=_csrf_token(headers))
            return LocalApiResponse(200, oauth.start_openai(principal))
        if path == "/providers/openai/oauth/poll" and method == "POST":
            if oauth is None: raise RuntimeError("Provider OAuth is unavailable.")
            identity.require_csrf(principal=principal, csrf_token=_csrf_token(headers))
            return LocalApiResponse(200, oauth.poll_openai(principal, _required_text(_json_object(body), "authSessionId")))
        if path == "/providers/gemini/oauth/start" and method == "POST":
            if oauth is None: raise RuntimeError("Provider OAuth is unavailable.")
            identity.require_csrf(principal=principal, csrf_token=_csrf_token(headers))
            return LocalApiResponse(200, oauth.start_gemini(principal, _required_text(_json_object(body), "redirectUri")))
        if path == "/providers/xai/oauth/start" and method == "POST":
            if oauth is None: raise RuntimeError("Provider OAuth is unavailable.")
            identity.require_csrf(principal=principal, csrf_token=_csrf_token(headers))
            return LocalApiResponse(200, oauth.start_xai(principal))
        if path == "/providers/xai/oauth/poll" and method == "POST":
            if oauth is None: raise RuntimeError("Provider OAuth is unavailable.")
            identity.require_csrf(principal=principal, csrf_token=_csrf_token(headers))
            return LocalApiResponse(200, oauth.poll_xai(principal, _required_text(_json_object(body), "authSessionId")))
        if path.startswith("/providers/ai-setup"):
            return self._handle_ai_setup(method=method, path=path, query=query, headers=headers,
                                         body=body, principal=principal, credentials=credentials)
        if self._voice_coordinator is None:
            raise RuntimeError("AI provider registry is unavailable.")
        descriptors = {item.provider_key: item for item in self._voice_coordinator.provider_descriptors()}
        if path == "/providers/catalog" and method == "GET":
            selected = credentials.selected_provider(
                user_id=principal.user_id, workspace_id=principal.workspace_id,
            )
            return LocalApiResponse(200, {"selectedProviderKey": selected, "voice": self._voice_choice(principal), "items": [
                {
                    **(
                        item_status := credentials.status(
                            principal, item.provider_key,
                            default_model_key=item.default_voice_model,
                            default_voice=item.default_voice,
                            default_background_model_key=item.default_text_model,
                        )
                    ),
                    "displayName": item.display_name,
                    "connectionMode": item.connection_mode,
                    "protocol": item.protocol,
                    "voices": list(item.voices),
                    "voiceModels": list(item.voice_models),
                    "textModels": list(item.text_models),
                    "negotiatedDataChannel": uses_subscription_live_transport(
                        auth_method=str(item_status.get("authMethod") or "api_key"),
                        model_key=str(item_status.get("modelKey") or item.default_voice_model),
                    ),
                    "dataChannelId": (
                        0
                        if uses_subscription_live_transport(
                            auth_method=str(item_status.get("authMethod") or "api_key"),
                            model_key=str(item_status.get("modelKey") or item.default_voice_model),
                        )
                        else None
                    ),
                    "selected": selected == item.provider_key,
                }
                for item in descriptors.values()
            ]})
        parts = path.removeprefix("/providers/").split("/")
        provider_key = parts[0] if parts else ""
        descriptor = descriptors.get(provider_key)
        if descriptor is None:
            return LocalApiResponse(404, {"error": {"code": "not_found", "message": "Not found."}})
        if len(parts) == 2 and parts[1] == "auth-method" and method == "POST":
            identity.require_csrf(principal=principal, csrf_token=_csrf_token(headers))
            credentials.select_auth_method(
                principal, provider_key=provider_key,
                auth_method=_required_text(_json_object(body), "authMethod"),
            )
            return LocalApiResponse(200, credentials.status(
                principal, provider_key, default_model_key=descriptor.default_voice_model,
                default_voice=descriptor.default_voice,
                default_background_model_key=descriptor.default_text_model,
            ))
        if len(parts) == 2 and parts[1] == "oauth" and method == "DELETE":
            identity.require_csrf(principal=principal, csrf_token=_csrf_token(headers))
            credentials.remove_oauth(principal, provider_key)
            return LocalApiResponse(200, credentials.status(
                principal, provider_key, default_model_key=descriptor.default_voice_model,
                default_voice=descriptor.default_voice,
                default_background_model_key=descriptor.default_text_model,
            ))
        if len(parts) == 2 and parts[1] == "select" and method == "POST":
            identity.require_csrf(principal=principal, csrf_token=_csrf_token(headers))
            credentials.select_provider(principal, provider_key)
            return LocalApiResponse(200, {"selectedProviderKey": provider_key})
        if len(parts) >= 3 and parts[1] == "users":
            target_user_id = parts[2]
            if not target_user_id or "/" in target_user_id:
                return LocalApiResponse(404, {"error": {"code": "not_found", "message": "Not found."}})
            if method == "GET":
                return LocalApiResponse(200, credentials.account_access_status(principal, target_user_id, provider_key))
            if method == "POST":
                identity.require_csrf(principal=principal, csrf_token=_csrf_token(headers))
                payload = _json_object(body)
                credentials.set_account_access(
                    principal, target_user_id=target_user_id,
                    provider_key=provider_key,
                    access_mode=_required_text(payload, "accessMode"),
                    api_key=_optional_text(payload, "apiKey"),
                    model_key=_optional_text(payload, "modelKey") or descriptor.default_voice_model,
                    background_model_key=_optional_text(payload, "backgroundModelKey") or descriptor.default_text_model,
                    voice=_optional_text(payload, "voice") or descriptor.default_voice,
                )
                return LocalApiResponse(200, credentials.account_access_status(principal, target_user_id, provider_key))
            return LocalApiResponse(404, {"error": {"code": "not_found", "message": "Not found."}})
        if len(parts) != 1:
            return LocalApiResponse(404, {"error": {"code": "not_found", "message": "Not found."}})
        if method == "GET":
            return LocalApiResponse(200, credentials.status(
                principal, provider_key, default_model_key=descriptor.default_voice_model,
                default_voice=descriptor.default_voice,
                default_background_model_key=descriptor.default_text_model,
            ))
        if method == "DELETE":
            identity.require_csrf(principal=principal, csrf_token=_csrf_token(headers))
            credentials.remove(principal, provider_key)
            return LocalApiResponse(200, {"status": "removed"})
        if method == "POST":
            identity.require_csrf(principal=principal, csrf_token=_csrf_token(headers))
            payload = _json_object(body)
            model_key = _required_text(payload, "modelKey")
            # Audio persona is an internal provider detail, not a user-facing model setting.
            voice = descriptor.default_voice
            background_model_key = (
                _optional_text(payload, "backgroundModelKey") or descriptor.default_text_model
            )
            api_key = _optional_text(payload, "apiKey")
            if api_key:
                credentials.set(
                    principal, provider_key=provider_key, api_key=api_key,
                    model_key=model_key, voice=voice, background_model_key=background_model_key,
                )
            else:
                credentials.update_preferences(
                    principal, provider_key=provider_key, model_key=model_key,
                    voice=voice, background_model_key=background_model_key,
                )
            return LocalApiResponse(200, credentials.status(
                principal, provider_key, default_model_key=descriptor.default_voice_model,
                default_voice=descriptor.default_voice,
                default_background_model_key=descriptor.default_text_model,
            ))
        return LocalApiResponse(404, {"error": {"code": "not_found", "message": "Not found."}})
