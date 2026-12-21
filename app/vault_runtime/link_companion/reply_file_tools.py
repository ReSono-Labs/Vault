"""Chat tools that attach a file or a generated image to the reply the owner gets in Link.

Only for chat turns that came from the Link phone app (their submission key starts ``link:``, as
``chat.py`` writes it). The files go into the turn's reply store (``reply_files.py``) and travel
in the finished run view's ``files[]``. Each tool result says exactly what was attached, so the
agent's reply never claims a file that is not on its way.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Any, Callable

from app.vault_runtime.link_companion.image_generation import SIZES, ImageGenerationError, ImageGenerator
from app.vault_runtime.link_companion.reply_files import (
    MAX_REPLY_DOCUMENT_BYTES, MAX_REPLY_FILES, ReplyFileRefused, ReplyFileStore,
)
from app.vault_runtime.system_agents.inventory import AgentKind
from app.vault_runtime.tools.definitions import ToolDefinition, ToolInvocationContext, ToolInvocationResult

ATTACH_TOOL = "reply_attach_file"
GENERATE_TOOL = "reply_generate_image"
_NOT_LINK = ("Not attached: reply files only reach the Link phone app, and this turn did not come from it. "
             "Do not say a file was sent.")
_HONEST = ("Link checks the file again when the reply finishes; if Link refuses it, the phone shows that the "
           "file was not delivered.")


def _size(count: int) -> str:
    if count >= 1024 * 1024:
        return f"{count / (1024 * 1024):.1f} MiB"
    return f"{count // 1024} KiB" if count >= 1024 else f"{count} bytes"


def _refused(message: str) -> ToolInvocationResult:
    return ToolInvocationResult(f"Not attached: {message} Tell the owner the file was not sent; do not say it was.",
                                {"attached": False, "reason": message}, is_error=True)


def _attached(store: ReplyFileStore, context: ToolInvocationContext, stored, extra: dict[str, Any] | None = None
              ) -> ToolInvocationResult:
    count = len(store.list(context.user_id, context.workspace_id, context.conversation_id or "", context.turn_id or ""))
    describe = stored.describe() | (extra or {})
    text = (f"Attached {stored.filename} ({stored.media_type}, {_size(stored.bytes)}) to this reply, file {count} "
            f"of at most {MAX_REPLY_FILES}. It is sent when your reply finishes; refer to it as attached. {_HONEST}")
    return ToolInvocationResult(text, {"attached": True, **describe})


def register_reply_file_tools(*, catalog: Any, store: ReplyFileStore, is_link_turn: Callable[[ToolInvocationContext], bool],
                              linked: Callable[[str, str], bool], workspace_files: Any = None,
                              generator: ImageGenerator | None = None) -> tuple[ToolDefinition, ...]:
    """Register the tools; returns their definitions (for the built-in grants)."""

    def scope(context: ToolInvocationContext) -> tuple[str, str, str, str] | None:
        if not context.conversation_id or not context.turn_id or context.voice_session_id:
            return None
        try:
            if not is_link_turn(context):
                return None
        except Exception:
            return None
        return context.user_id, context.workspace_id, context.conversation_id, context.turn_id

    def attach(context: ToolInvocationContext, arguments: dict[str, object]) -> ToolInvocationResult:
        ids = scope(context)
        if ids is None:
            return ToolInvocationResult(_NOT_LINK, {"attached": False}, is_error=True)
        if workspace_files is None:
            return _refused("Vault's files are unavailable.")
        file_key = str(arguments.get("fileKey") or "").strip()
        share_id = str(arguments.get("shareId") or "").strip() or None
        if not file_key:
            return _refused("fileKey is required.")
        principal = _principal(context)
        try:
            parent = str(PurePosixPath(file_key).parent)
            listing = workspace_files.list_directory(principal=principal, directory=None if parent in ("", ".") else parent,
                                                     share_id=share_id, for_agent=True)
            entry = next((e for e in listing.entries if e.path.casefold() == file_key.casefold()), None)
            if entry is None or entry.kind != "file":
                return _refused("That file was not found.")
            if (entry.sizeBytes or 0) > MAX_REPLY_DOCUMENT_BYTES:
                return _refused("The file is over Link's limit (20 MiB for an image, 50 MiB for a document).")
            filename, media_type, content = workspace_files.read_file_bytes(
                principal=principal, file_key=entry.path, share_id=share_id)
        except Exception:
            return _refused("That file could not be read.")
        name = str(arguments.get("filename") or "").strip() or filename
        declared = media_type if media_type and media_type != "application/octet-stream" else None
        try:
            stored = store.add(*ids, data=content, media_type=declared, filename=name)
        except ReplyFileRefused as refusal:
            return _refused(str(refusal))
        return _attached(store, context, stored, {"source": "vault_file"})

    def generate(context: ToolInvocationContext, arguments: dict[str, object]) -> ToolInvocationResult:
        ids = scope(context)
        if ids is None:
            return ToolInvocationResult(_NOT_LINK, {"attached": False}, is_error=True)
        if generator is None:
            return _refused("Image generation is not set up in Vault.")
        try:
            data, account = generator.generate(user_id=context.user_id, workspace_id=context.workspace_id,
                                               prompt=str(arguments.get("prompt") or ""),
                                               size=str(arguments.get("size") or "1024x1024"))
        except ImageGenerationError as exc:
            return _refused(str(exc))
        name = str(arguments.get("filename") or "").strip() or "generated-image"
        try:
            stored = store.add(*ids, data=data, media_type=None, filename=name)
        except ReplyFileRefused as refusal:
            return _refused(f"The generated image cannot be sent: {refusal}")
        return _attached(store, context, stored, {"source": "generated", "provider": account.label})

    attach_definition = ToolDefinition(
        tool_id="builtin.link-reply-attach-file.v1", name=ATTACH_TOOL,
        description=("LINK PHONE CHAT ONLY. Attach a file from Vault's files to this reply so the owner gets it in the "
                     "Link app: an image (PNG, JPEG, GIF, WebP, HEIC, up to 20 MiB) or a document (PDF, text, Markdown, "
                     "CSV, JSON, RTF, DOCX, XLSX, PPTX, up to 50 MiB); at most 4 files and about 10 MiB in total per "
                     "reply. SVG, HTML, macros, programs and archives are never sent. Say a file is attached only "
                     "after this tool answers attached=true; when it refuses, tell the owner the file was not sent."),
        input_schema={"type": "object", "properties": {
            "fileKey": {"type": "string", "description": "The file's path, as the workspace file tools name it."},
            "shareId": {"type": "string", "description": "Only for a file in a folder shared with the owner."},
            "filename": {"type": "string", "description": "Optional name the owner sees."},
        }, "required": ["fileKey"], "additionalProperties": False},
        handler=attach, effect_class="read", audiences=frozenset({AgentKind.VOICE}), conversation_only=True,
        availability=linked,
    )
    definitions = [attach_definition]
    if generator is not None:
        definitions.append(ToolDefinition(
            tool_id="builtin.link-reply-generate-image.v1", name=GENERATE_TOOL,
            description=("LINK PHONE CHAT ONLY. Make an image from a description with the owner's own AI account in "
                         "Vault and attach it to this reply (PNG or the provider's raster format; never SVG). Use it "
                         "when the owner asks for a picture, drawing, illustration or similar. Each image uses the "
                         "owner's provider usage. Say the image is attached only after this tool answers attached=true; "
                         "when it refuses, tell the owner no image was sent."),
            input_schema={"type": "object", "properties": {
                "prompt": {"type": "string", "description": "What the image shows, in detail."},
                "size": {"type": "string", "enum": list(SIZES), "description": "Square (default), landscape or portrait."},
                "filename": {"type": "string", "description": "Optional name the owner sees."},
            }, "required": ["prompt"], "additionalProperties": False},
            handler=generate, effect_class="write", audiences=frozenset({AgentKind.VOICE}), conversation_only=True,
            availability=lambda user, workspace: linked(user, workspace) and generator.available(user, workspace),
        ))
    for definition in definitions:
        catalog.register(definition)
    return tuple(definitions)


def _principal(context: ToolInvocationContext):
    from app.vault_runtime.local_identity.models import LocalPrincipal
    return LocalPrincipal(user_id=context.user_id, username="agent", display_name="Agent",
                          experience_style="balanced", is_device_owner=False,
                          session_id=context.local_session_id or context.execution_id,
                          workspace_id=context.workspace_id, expires_at=datetime.now(UTC))


def link_turn_checker(database_url: str) -> Callable[[ToolInvocationContext], bool]:
    """Whether the context's turn came from Link (``chat.py`` submits it as ``link:<message id>``)."""
    def check(context: ToolInvocationContext) -> bool:
        import psycopg
        with psycopg.connect(database_url, connect_timeout=5) as connection:
            row = connection.execute(
                """SELECT submission_key FROM vault_private.vault_conversation_turns
                   WHERE user_id=%s AND workspace_id=%s AND conversation_id=%s AND turn_id=%s""",
                (context.user_id, context.workspace_id, context.conversation_id, context.turn_id)).fetchone()
        return bool(row and str(row[0]).startswith("link:"))
    return check


@dataclass
class LinkReplyFiles:
    """What the Link routes need: the store (run view), the generator (capabilities) and the
    tools' built-in grants (given when a Link message arrives, as Link's own tools are)."""
    store: ReplyFileStore
    generator: ImageGenerator | None = None
    authority: Any = None
    definitions: tuple[ToolDefinition, ...] = field(default_factory=tuple)
    _granted: set = field(default_factory=set)

    def image_generation(self, user_id: str, workspace_id: str) -> bool:
        return self.generator is not None and self.generator.available(user_id, workspace_id)

    def ensure_grants(self, principal: Any) -> None:
        key = (principal.user_id, principal.workspace_id)
        if self.authority is None or not self.definitions or key in self._granted:
            return
        self.authority.ensure_builtin_grants(user_id=principal.user_id, workspace_id=principal.workspace_id,
                                             definitions=self.definitions)
        self._granted.add(key)
