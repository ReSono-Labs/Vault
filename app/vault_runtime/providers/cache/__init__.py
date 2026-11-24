"""Prompt cache adapters (DCI CACHE-SPEC, CACHE-BUILTIN).

A cache adapter is a data file, never code: which requests it matches, where the cache grouping
key goes (a body field or a header), constant extra body fields, extra response includes, cache
retention, and where the provider reports cached tokens. The shared runner applies the matching
adapter to every text call. Built-in adapters ship in ``builtin/``; agent-drafted ones
(CACHE-BUILDER) use the same schema and stay inactive until the owner approves them.

A provider that rejects an adapter's hint gets one retry without it; the adapter is then marked
stale for this process and reported (CACHE-NOTICE).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import re
import threading
from typing import Any, Mapping

BUILTIN_DIR = Path(__file__).with_name("builtin")
SCHEMA_VERSION = 1

_FIELDS = {"id", "version", "description", "match", "group", "body", "include", "retention", "usage", "minTokens"}
_MATCH_FIELDS = {"providers", "authMethods", "modelApis", "models"}
# alsoHeaders: headers that carry the same grouping key (ChatGPT routes its cache by session-id).
_GROUP_FIELDS = {"place", "name", "alsoHeaders"}
_USAGE_FIELDS = {"input", "cached", "written"}
_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}")
_HEADER = re.compile(r"[A-Za-z][A-Za-z0-9-]{0,63}")
_PATH = re.compile(r"[a-z_]+(\.[a-z_]+){0,4}")
_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
# Response includes Vault understands; anything else is refused.
_INCLUDES = {"reasoning.encrypted_content"}
_RETENTIONS = {"in_memory", "24h", "12h"}   # 12h: GPT-6 models (24h is for earlier ones)
_SDK_RETENTIONS = {"in_memory", "24h"}      # what agents.ModelSettings.prompt_cache_retention accepts
_MODEL_APIS = {"responses", "chat_completions", "any_llm"}
# Names a spec may never set: they carry credentials or change where a request goes.
_FORBIDDEN = re.compile(r"(?i)(key|token|secret|auth|password|cookie|url|host|endpoint|base)")
_ALLOWED_KEY_NAMES = {"prompt_cache_key"}


class CacheSpecError(ValueError):
    """The adapter file is invalid; ``problems`` lists every reason."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass(frozen=True, slots=True)
class CacheSpec:
    id: str
    version: int
    description: str
    providers: tuple[str, ...]
    auth_methods: tuple[str, ...] = ()
    model_apis: tuple[str, ...] = ()
    models: tuple[str, ...] = ()         # prefixes; empty matches every model
    group_place: str = "none"            # body, header or none
    group_name: str | None = None
    group_headers: tuple[str, ...] = ()
    body: Mapping[str, Any] = field(default_factory=dict)
    include: tuple[str, ...] = ()
    retention: str | None = None
    usage: Mapping[str, str] = field(default_factory=dict)
    min_tokens: int = 1024
    source: str = "builtin"

    def matches(self, provider: str, auth_method: str | None, model_api: str, model: str) -> bool:
        return (provider in self.providers
                and (not self.auth_methods or (auth_method or "api_key") in self.auth_methods)
                and (not self.model_apis or model_api in self.model_apis)
                and (not self.models or any(model.startswith(prefix) for prefix in self.models)))

    def hint_names(self) -> tuple[str, ...]:
        """The request fields this adapter adds, for spotting a provider that rejects them."""
        names = list(self.body)
        if self.group_place != "none" and self.group_name:
            names.append(self.group_name)
        if self.include:
            names.append("include")
        if self.retention:
            names.append("prompt_cache_retention")
        return tuple(names)


def _no_forbidden_values(value: Any, where: str, problems: list[str], depth: int = 0) -> None:
    if depth > 3:
        problems.append(f"{where} is nested too deeply")
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str) or not _NAME.fullmatch(key) or _FORBIDDEN.search(key):
                problems.append(f"{where} has a field name that is not allowed: {key!r}")
            _no_forbidden_values(item, f"{where}.{key}", problems, depth + 1)
    elif isinstance(value, list):
        if len(value) > 8:
            problems.append(f"{where} has too many items")
        for item in value:
            _no_forbidden_values(item, where, problems, depth + 1)
    elif isinstance(value, str):
        if len(value) > 64 or "://" in value or "/" in value or "{" in value:
            problems.append(f"{where} has a value that is not allowed")
    elif not isinstance(value, (bool, int, float)) and value is not None:
        problems.append(f"{where} has a value that is not allowed")


def parse_spec(raw: Any, *, source: str = "builtin") -> CacheSpec:
    """Validate one adapter (the dict from its JSON file). Every problem is reported at once."""
    problems: list[str] = []
    if not isinstance(raw, Mapping):
        raise CacheSpecError(["the adapter must be a JSON object"])
    unknown = set(raw) - _FIELDS
    if unknown:
        problems.append("unknown fields: " + ", ".join(sorted(unknown)))
    spec_id = raw.get("id")
    if not isinstance(spec_id, str) or not _ID.fullmatch(spec_id):
        problems.append("id must be lowercase letters, digits and dashes")
    if raw.get("version") != SCHEMA_VERSION:
        problems.append(f"version must be {SCHEMA_VERSION}")
    description = raw.get("description", "")
    if not isinstance(description, str) or len(description) > 300:
        problems.append("description must be text up to 300 characters")
    match = raw.get("match")
    if not isinstance(match, Mapping) or not match.get("providers"):
        problems.append("match.providers is required")
        match = {}
    if set(match) - _MATCH_FIELDS:
        problems.append("unknown match fields: " + ", ".join(sorted(set(match) - _MATCH_FIELDS)))
    lists = {}
    for name in _MATCH_FIELDS:
        value = match.get(name, [])
        if not isinstance(value, list) or not all(isinstance(item, str) and 0 < len(item) <= 64 for item in value):
            problems.append(f"match.{name} must be a list of short names")
            value = []
        lists[name] = tuple(value)
    if set(lists["modelApis"]) - _MODEL_APIS:
        problems.append("match.modelApis may only name responses, chat_completions or any_llm")
    group = raw.get("group", {"place": "none"})
    if not isinstance(group, Mapping) or set(group) - _GROUP_FIELDS:
        problems.append("group must have only place and name")
        group = {"place": "none"}
    place, name = group.get("place", "none"), group.get("name")
    if place not in {"body", "header", "none"}:
        problems.append("group.place must be body, header or none")
    elif place == "body" and name not in _ALLOWED_KEY_NAMES and not (isinstance(name, str) and _NAME.fullmatch(name)
                                                                     and not _FORBIDDEN.search(name)):
        problems.append("group.name is not an allowed body field")
    elif place == "header" and not (isinstance(name, str) and _HEADER.fullmatch(name)
                                    and not _FORBIDDEN.search(name)):
        problems.append("group.name is not an allowed header")
    also_headers = group.get("alsoHeaders", [])
    if not isinstance(also_headers, list) or len(also_headers) > 3 or not all(
            isinstance(item, str) and _HEADER.fullmatch(item) and not _FORBIDDEN.search(item) for item in also_headers):
        problems.append("group.alsoHeaders must be up to 3 allowed header names")
        also_headers = []
    body = raw.get("body", {})
    if not isinstance(body, Mapping):
        problems.append("body must be an object")
        body = {}
    _no_forbidden_values(body, "body", problems)
    include = raw.get("include", [])
    if not isinstance(include, list) or set(include) - _INCLUDES:
        problems.append("include may only contain " + ", ".join(sorted(_INCLUDES)))
        include = []
    retention = raw.get("retention")
    if retention is not None and retention not in _RETENTIONS:
        problems.append("retention must be in_memory, 12h or 24h")
    usage = raw.get("usage", {})
    if not isinstance(usage, Mapping) or set(usage) - _USAGE_FIELDS or not all(
            isinstance(value, str) and _PATH.fullmatch(value) for value in usage.values()):
        problems.append("usage must map input, cached and written to field paths like input_tokens_details.cached_tokens")
        usage = {}
    min_tokens = raw.get("minTokens", 1024)
    if not isinstance(min_tokens, int) or isinstance(min_tokens, bool) or not 0 <= min_tokens <= 100_000:
        problems.append("minTokens must be a whole number up to 100000")
        min_tokens = 1024
    if problems:
        raise CacheSpecError(problems)
    return CacheSpec(
        id=str(spec_id), version=SCHEMA_VERSION, description=str(description),
        providers=lists["providers"], auth_methods=lists["authMethods"], model_apis=lists["modelApis"],
        models=lists["models"], group_place=str(place), group_name=name if place != "none" else None,
        group_headers=tuple(also_headers) if place != "none" else (),
        body=dict(body), include=tuple(include), retention=retention, usage=dict(usage),
        min_tokens=int(min_tokens), source=source)


@lru_cache(maxsize=1)
def builtin_specs() -> tuple[CacheSpec, ...]:
    specs = []
    for path in sorted(BUILTIN_DIR.glob("*.json")):
        specs.append(parse_spec(json.loads(path.read_text(encoding="utf-8")), source="builtin"))
    return tuple(specs)


_STALE: set[str] = set()
_EXTRA: dict[tuple[str, str], tuple[CacheSpec, ...]] = {}
_LOCK = threading.Lock()


def mark_stale(spec: CacheSpec) -> None:
    with _LOCK:
        _STALE.add(spec.id)


def is_stale(spec: CacheSpec) -> bool:
    return spec.id in _STALE


def set_workspace_specs(user_id: str, workspace_id: str, specs: tuple[CacheSpec, ...]) -> None:
    """Approved agent-built adapters for one workspace (CACHE-BUILDER); they win over built-ins."""
    with _LOCK:
        _EXTRA[(user_id, workspace_id)] = specs


def spec_for(provider: str, auth_method: str | None, model_api: str, model: str, *,
             user_id: str | None = None, workspace_id: str | None = None) -> CacheSpec | None:
    """The adapter for one request, or None (no adapter: the provider's own automatic caching only).
    Approved workspace adapters win over built-ins; within each group an adapter that names models
    (for example openai-api-gpt6) wins over a general one, whatever the file names."""
    extra = _EXTRA.get((user_id or "", workspace_id or ""), ())
    for group in (extra, builtin_specs()):
        matches = [spec for spec in group
                   if spec.matches(provider, auth_method, model_api, model) and not is_stale(spec)]
        if matches:
            return sorted(matches, key=lambda spec: not spec.models)[0]
    return None


def group_key(*parts: str | None) -> str:
    """A stable, opaque grouping value: the same work in the same place gets the same key."""
    digest = sha256("\x1f".join(part or "" for part in parts).encode()).hexdigest()[:40]
    return f"vault-{digest}"


def model_settings_kwargs(spec: CacheSpec | None, key: str | None, *, model_api: str) -> dict[str, Any]:
    """ModelSettings fields for an adapter: the grouping key, body fields, includes, retention."""
    if spec is None:
        return {}
    kwargs: dict[str, Any] = {}
    body = dict(spec.body)
    if spec.group_place == "body" and key and spec.group_name:
        if spec.group_name == "prompt_cache_key" and model_api in {"responses", "chat_completions"}:
            kwargs["extra_args"] = {"prompt_cache_key": key}   # a real OpenAI SDK argument
        else:
            body[spec.group_name] = key
    if spec.group_place == "header" and key and spec.group_name:
        kwargs["extra_headers"] = {spec.group_name: key}
    if key and spec.group_headers:
        kwargs["extra_headers"] = {**kwargs.get("extra_headers", {}), **{name: key for name in spec.group_headers}}
    if body:
        if model_api == "any_llm":
            kwargs["extra_args"] = {**kwargs.get("extra_args", {}), **body}
        else:
            kwargs["extra_body"] = body
    if spec.include and model_api == "responses":
        kwargs["response_include"] = list(spec.include)
    if spec.retention and model_api == "responses":
        if spec.retention in _SDK_RETENTIONS:
            kwargs["prompt_cache_retention"] = spec.retention
        else:
            # The Agents SDK field only takes in_memory or 24h; newer values (12h for GPT-6) go in
            # the request body, so a provider that refuses them gets the usual one retry without hints.
            kwargs["extra_body"] = {**kwargs.get("extra_body", {}), "prompt_cache_retention": spec.retention}
    return kwargs


def rejected_hint(spec: CacheSpec | None, error: BaseException) -> bool:
    """Whether a provider error is a refusal of this adapter's hint (a 400 naming one of its fields)."""
    if spec is None:
        return False
    status = getattr(error, "status_code", None) or getattr(getattr(error, "response", None), "status_code", None)
    if status not in {400, 422}:
        return False
    text = str(error).lower()
    return any(name.lower() in text for name in spec.hint_names()) or "unrecognized" in text or "unknown parameter" in text


def request_fields(provider: str, model_api: str, model: str, *group_parts: str | None,
                   user_id: str | None = None, workspace_id: str | None = None) -> tuple[dict[str, Any], dict[str, str], CacheSpec | None]:
    """(body fields, headers, adapter) for a raw HTTP call that builds its own JSON body."""
    spec = spec_for(provider, None, model_api, model, user_id=user_id, workspace_id=workspace_id)
    if spec is None:
        return {}, {}, None
    key = group_key(user_id, workspace_id, *group_parts, model)
    body: dict[str, Any] = dict(spec.body)
    headers: dict[str, str] = {}
    if spec.group_place == "body" and spec.group_name:
        body[spec.group_name] = key
    elif spec.group_place == "header" and spec.group_name:
        headers[spec.group_name] = key
    for name in spec.group_headers:
        headers[name] = key
    if spec.include and model_api == "responses":
        body["include"] = list(spec.include)
    if spec.retention and model_api == "responses":
        body["prompt_cache_retention"] = spec.retention
    return body, headers, spec
