"""Image generation for Link replies, with the AI accounts the owner connected in Vault.

Link holds no image-provider key (D-131): Vault makes the image with its own account and sends it
as an ordinary reply file (``reply_files.py``). Link contract: SHAREDUX C-IMAGEGEN.

Which account (Vault's AI setup, no new setting):
1. The main assistant's account (the ``assistant`` job, else the selected provider), when it is one
   of OpenAI (API key or ChatGPT sign-in), xAI or Gemini.
2. Otherwise the first connected account of OpenAI, Gemini, xAI.
For OpenAI the sign-in method chosen in AI setup is used: the ChatGPT sign-in (the Codex Responses
endpoint with the hosted ``image_generation`` tool, as the Codex CLI does) when it is selected and
connected, else the API key (the Images API). A key kept next to a selected ChatGPT sign-in is not
used: it is billed separately and can have no API credits.

Each image is asked for as PNG (OpenAI) or read as the provider returns it, then checked by content
like every reply file: SVG or any other type is never sent.
"""
from __future__ import annotations

import base64
import json
import logging
from dataclasses import dataclass
from time import monotonic
from typing import Any, Callable

import httpx

from app.vault_runtime.providers.endpoints import OPENAI_API_BASE, XAI_BASE, CHATGPT_CODEX_BASE

_LOG = logging.getLogger(__name__)

IMAGE_PROVIDERS = ("openai", "gemini", "xai")
# Image models per provider (provider docs, read 2026-12-21): OpenAI Images API
# ``gpt-image-2.5-flare`` (fast everyday generation), xAI ``grok-imagine-image-2.0``, Gemini
# ``gemini-3.1-flash-image``. The ChatGPT sign-in names no image model: its hosted tool picks one.
IMAGE_MODELS = {"openai": "gpt-image-2.5-flare", "xai": "grok-imagine-image-2.0",
                "gemini": "gemini-3.1-flash-image"}
MAX_PROMPT_CHARS = 4_000
SIZES = ("1024x1024", "1536x1024", "1024x1536")
GENERATION_TIMEOUT = 120.0
_AVAILABLE_TTL = 30.0
_INSTRUCTIONS = ("Generate exactly one image for the user's description with the image_generation tool. "
                 "Do not answer in text.")


class ImageGenerationError(RuntimeError):
    """Generation did not produce an image. The message is safe to show the agent."""


@dataclass(frozen=True, slots=True)
class ImageAccount:
    provider_key: str
    auth_method: str          # api_key, chatgpt_oauth, gemini_oauth, xai_oauth

    @property
    def label(self) -> str:
        if self.provider_key == "openai":
            return "OpenAI (ChatGPT sign-in)" if self.auth_method == "chatgpt_oauth" else "OpenAI"
        return {"xai": "xAI", "gemini": "Gemini"}[self.provider_key]

    @property
    def model(self) -> str | None:
        return None if self.auth_method == "chatgpt_oauth" else IMAGE_MODELS[self.provider_key]


def _scoped(user_id: str, workspace_id: str) -> Any:
    return type("ScopedPrincipal", (), {"user_id": user_id, "workspace_id": workspace_id})()


def choose_account(credentials: Any, *, user_id: str, workspace_id: str) -> ImageAccount | None:
    """The account image generation uses, from Vault's saved AI setup only (no network, no
    secrets read). None when no connected account can make images."""
    accounts_of = getattr(credentials, "accounts", None)
    if not callable(accounts_of):
        return None
    try:
        accounts = {str(a.get("providerKey")): a for a in accounts_of(_scoped(user_id, workspace_id))}
    except Exception:
        return None

    def usable(provider: str, method: str | None = None) -> ImageAccount | None:
        account = accounts.get(provider)
        if provider not in IMAGE_PROVIDERS or account is None:
            return None
        if provider == "openai":
            if account.get("oauthConnected") and (method or account.get("authMethod")) == "chatgpt_oauth":
                return ImageAccount("openai", "chatgpt_oauth")
            if account.get("apiKeyConnected"):
                return ImageAccount("openai", "api_key")
            return None
        if method == "api_key" and not account.get("apiKeyConnected"):
            return None
        chosen = method or str(account.get("authMethod") or "api_key")
        if chosen == "api_key" and not account.get("apiKeyConnected"):
            return None
        if chosen != "api_key" and not account.get("oauthConnected"):
            return None
        return ImageAccount(provider, chosen)

    main_provider, main_method = None, None
    try:
        assignment = credentials.job_assignment(user_id=user_id, workspace_id=workspace_id, job="assistant") \
            if callable(getattr(credentials, "job_assignment", None)) else None
        if assignment and assignment.get("providerKey") not in (None, "same", "off"):
            main_provider, main_method = str(assignment["providerKey"]), assignment.get("authMethod")
        elif callable(getattr(credentials, "selected_provider", None)):
            main_provider = credentials.selected_provider(user_id=user_id, workspace_id=workspace_id)
    except Exception:
        main_provider = None
    if main_provider:
        account = usable(main_provider, main_method)
        if account is not None:
            return account
    for provider in IMAGE_PROVIDERS:
        account = usable(provider)
        if account is not None:
            return account
    return None


class ImageGenerator:
    """Makes one image with the owner's account. ``post`` and ``stream`` are httpx calls (tests
    replace them)."""

    def __init__(self, *, credentials: Any, post: Callable[..., Any] | None = None,
                 stream: Callable[..., Any] | None = None) -> None:
        self.credentials = credentials
        self._post = post or httpx.post
        self._stream = stream or httpx.stream
        self._cache: dict[tuple[str, str], tuple[float, ImageAccount | None]] = {}

    def account(self, user_id: str, workspace_id: str) -> ImageAccount | None:
        key = (user_id, workspace_id)
        hit = self._cache.get(key)
        if hit is not None and monotonic() - hit[0] < _AVAILABLE_TTL:
            return hit[1]
        account = choose_account(self.credentials, user_id=user_id, workspace_id=workspace_id)
        self._cache[key] = (monotonic(), account)
        return account

    def available(self, user_id: str, workspace_id: str) -> bool:
        return self.account(user_id, workspace_id) is not None

    def _credential(self, account: ImageAccount, user_id: str, workspace_id: str) -> Any:
        principal = _scoped(user_id, workspace_id)
        if account.auth_method == "api_key":
            return self.credentials.resolve_api_key(principal, account.provider_key)
        return self.credentials.resolve(principal, account.provider_key, auth_method=account.auth_method)

    def generate(self, *, user_id: str, workspace_id: str, prompt: str, size: str = "1024x1024"
                 ) -> tuple[bytes, ImageAccount]:
        """(image bytes, account). Raises ImageGenerationError."""
        prompt = " ".join(str(prompt or "").split())
        if not prompt:
            raise ImageGenerationError("Describe the image to make.")
        if len(prompt) > MAX_PROMPT_CHARS:
            raise ImageGenerationError(f"The description is over {MAX_PROMPT_CHARS} characters.")
        size = size if size in SIZES else "1024x1024"
        self._cache.pop((user_id, workspace_id), None)
        account = self.account(user_id, workspace_id)
        if account is None:
            raise ImageGenerationError("No AI account that can make images is connected in Vault "
                                       "(OpenAI, ChatGPT sign-in, xAI or Gemini). Add one in AI setup.")
        try:
            credential = self._credential(account, user_id, workspace_id)
            if account.provider_key == "openai" and account.auth_method == "chatgpt_oauth":
                data, usage = self._chatgpt(credential.value, prompt, size,
                                            self._codex_model(user_id, workspace_id))
            elif account.provider_key == "openai":
                data, usage = self._openai(credential.value, prompt, size)
            elif account.provider_key == "xai":
                data, usage = self._xai(credential.value, prompt)
            else:
                data, usage = self._gemini(credential, prompt)
        except ImageGenerationError:
            raise
        except Exception as exc:
            # Provider answers can carry account details; only the kind of failure is logged.
            _LOG.warning("link_image_generation_failed provider=%s method=%s %s%s", account.provider_key,
                         account.auth_method, type(exc).__name__, _failure_detail(exc))
            raise ImageGenerationError(f"{account.label} did not make the image.") from None
        self._record(account, usage, user_id, workspace_id)
        return data, account

    def _codex_model(self, user_id: str, workspace_id: str) -> str:
        """The ChatGPT sign-in runs the hosted tool under the main assistant's text model."""
        try:
            assignment = self.credentials.job_assignment(user_id=user_id, workspace_id=workspace_id, job="assistant")
            if assignment and assignment.get("providerKey") == "openai" and assignment.get("modelKey"):
                return str(assignment["modelKey"])
            _credential, model = self.credentials.background_access(
                user_id=user_id, workspace_id=workspace_id, provider_key="openai")
            return str(model)
        except Exception:
            raise ImageGenerationError("The ChatGPT sign-in has no model chosen in AI setup.") from None

    def _openai(self, key: str, prompt: str, size: str) -> tuple[bytes, Any]:
        response = self._post(OPENAI_API_BASE + "/images/generations",
                              headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                              json={"model": IMAGE_MODELS["openai"], "prompt": prompt, "n": 1, "size": size,
                                    "output_format": "png"},
                              timeout=GENERATION_TIMEOUT)
        response.raise_for_status()
        value = response.json()
        return _b64(_first(value.get("data"), "b64_json")), value

    def _xai(self, key: str, prompt: str) -> tuple[bytes, Any]:
        response = self._post(XAI_BASE + "/images/generations",
                              headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                              json={"model": IMAGE_MODELS["xai"], "prompt": prompt, "n": 1,
                                    "response_format": "b64_json"},
                              timeout=GENERATION_TIMEOUT)
        response.raise_for_status()
        value = response.json()
        return _b64(_first(value.get("data"), "b64_json")), value

    def _gemini(self, credential: Any, prompt: str) -> tuple[bytes, Any]:
        headers = {"Content-Type": "application/json"}
        if getattr(credential, "auth_method", "api_key") == "api_key":
            headers["x-goog-api-key"] = credential.value
        else:
            headers["Authorization"] = f"Bearer {credential.value}"
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{IMAGE_MODELS['gemini']}:generateContent"
        response = self._post(url, headers=headers, timeout=GENERATION_TIMEOUT, json={
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"responseModalities": ["IMAGE"]},
        })
        response.raise_for_status()
        value = response.json()
        for candidate in value.get("candidates") or []:
            content = candidate.get("content") if isinstance(candidate, dict) else None
            for part in (content or {}).get("parts") or []:
                inline = part.get("inlineData") or part.get("inline_data") if isinstance(part, dict) else None
                if isinstance(inline, dict) and isinstance(inline.get("data"), str):
                    return _b64(inline["data"]), value
        raise ImageGenerationError("Gemini returned no image (the description may have been refused).")

    def _chatgpt(self, token: str, prompt: str, size: str, model: str) -> tuple[bytes, Any]:
        from app.vault_runtime.voice.openai_realtime import chatgpt_account_id
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                   "Accept": "text/event-stream", "OpenAI-Beta": "responses=experimental",
                   "originator": "resono_vault"}
        account = chatgpt_account_id(token)
        if account:
            headers["chatgpt-account-id"] = account
        payload = {"model": model, "instructions": _INSTRUCTIONS,
                   "input": [{"role": "user", "content": [{"type": "input_text", "text": prompt}]}],
                   "tools": [{"type": "image_generation", "output_format": "png", "size": size}],
                   "tool_choice": "required", "store": False, "stream": True}
        with self._stream("POST", CHATGPT_CODEX_BASE + "/responses", headers=headers, json=payload,
                          timeout=GENERATION_TIMEOUT) as response:
            if response.status_code >= 400:
                response.read()
                raise ImageGenerationError(f"The ChatGPT sign-in refused the image (HTTP {response.status_code}).")
            return _image_from_stream(response.iter_lines())

    @staticmethod
    def _record(account: ImageAccount, usage: Any, user_id: str, workspace_id: str) -> None:
        from app.vault_runtime import model_usage
        provider = "openai-chatgpt" if account.auth_method == "chatgpt_oauth" else account.provider_key
        counts = (model_usage.from_gemini_json(usage) if account.provider_key == "gemini"
                  else model_usage.from_responses_json(usage))
        model_usage.record(provider, account.model or "image_generation", "image_generation", counts,
                           scope=model_usage.UsageScope(user_id, workspace_id))


def _failure_detail(exc: Exception) -> str:
    """HTTP status and the provider's error code/type (e.g. ``insufficient_quota``), never the
    message or body: those can name the account."""
    response = getattr(exc, "response", None) if isinstance(exc, httpx.HTTPStatusError) else None
    if response is None:
        return ""
    detail = f" status={response.status_code}"
    try:
        error = response.json().get("error")
    except Exception:
        error = None
    if isinstance(error, dict):
        for field in ("type", "code"):
            value = error.get(field)
            if isinstance(value, str) and value and len(value) <= 64 and value.replace("_", "").isalnum():
                detail += f" {field}={value}"
    return detail


def _first(items: Any, field: str) -> Any:
    if isinstance(items, list) and items and isinstance(items[0], dict):
        return items[0].get(field)
    return None


def _b64(value: Any) -> bytes:
    if not isinstance(value, str) or not value:
        raise ImageGenerationError("The provider returned no image (it may have refused the description).")
    try:
        return base64.b64decode(value, validate=False)
    except (ValueError, TypeError):
        raise ImageGenerationError("The provider returned an unreadable image.") from None


def _image_from_stream(lines: Any) -> tuple[bytes, Any]:
    """The image of an ``image_generation_call`` in a Responses event stream."""
    final: dict[str, Any] = {}
    image: str | None = None
    failure: str | None = None
    for line in lines:
        if not isinstance(line, str) or not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            event = json.loads(data)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "error" or kind == "response.failed":
            failure = failure or "failed"
        item = event.get("item") if kind == "response.output_item.done" else None
        if isinstance(item, dict) and item.get("type") == "image_generation_call" and isinstance(item.get("result"), str):
            image = item["result"]
        if kind in ("response.completed", "response.done") and isinstance(event.get("response"), dict):
            final = event["response"]
            for out in final.get("output") or []:
                if isinstance(out, dict) and out.get("type") == "image_generation_call" and isinstance(out.get("result"), str):
                    image = image or out["result"]
    if image is None:
        raise ImageGenerationError("The ChatGPT sign-in made no image" + (" (the request failed)." if failure else "."))
    return _b64(image), final
