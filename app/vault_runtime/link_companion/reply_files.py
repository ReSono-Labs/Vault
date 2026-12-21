"""Reply files for the paired Link Companion: images and documents the agent sends with a reply.

Link contract: SHAREDUX ``CONTRACTS.md`` C-FILES (images, §C-FILES.3/.5/.6/.7) and C-DOCS
(documents, §C-DOCS.2/.3). Link's reader is ``connector/chat/engine/src/backend/companion_http.rs``
``companion_poll``: a completed run view's ``files[]`` items carry the Front Door ``output_file``
fields ``{"type": "output_file", "media_type", "filename", "data_base64"}``.

How Vault sends them:
- Inline only. Link's upload route (``POST /agent/v1/files``) needs the turn's ``X-Link-Turn-Token``,
  and the companion wire carries no Link metadata, so Vault never gets one. Vault does not hold the
  Link tools key either (the host worker does). So every file travels as ``data_base64`` inside the
  run view, and the whole run view must stay within Link's reply bound (``MAX_CHAT_REPLY``, 15 MiB).
- Types are checked by content, never by name, with Link's table. SVG, HTML, macros, executables and
  archives are refused here, so the agent learns about a refusal before it writes its reply.
- Link checks every file again. A file Link refuses is dropped and the phone shows the
  ``reply_attachment_dropped`` note.

Files are kept on disk under Vault's data folder (folder 0700, files 0600), per turn, until Link
has read the finished run; old turns are removed after ``RETENTION_SECONDS``.
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import struct
import time
import zipfile
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from threading import Lock
from typing import Any

# --- Link's bounds (core link-protocol chat_bounds.rs; engine reply_files.rs) ----------------
MAX_REPLY_IMAGE_BYTES = 20_971_520          # C-FILES.5: 20 MiB per image
MAX_REPLY_DOCUMENT_BYTES = 52_428_800       # C-DOCS.3: 50 MiB per document
MAX_REPLY_FILES = 4                         # MAX_REPLY_ATTACHMENTS: images and documents together
MAX_REPLY_FILES_TOTAL = 104_857_600         # 100 MiB per reply
MAX_INLINE_DATA = 1_572_864                 # GH-07: files up to this also reach older phones inline
MAX_CHAT_REPLY = 15 * 1024 * 1024           # the whole run view Link reads (plus a 64 KiB frame)
MAX_ATTACHMENT_NAME = 128                   # bytes, after cleaning
# Base64 characters of all files in one run view. 1 MiB is kept for the reply text, cards and
# messages, so the run view stays inside MAX_CHAT_REPLY.
RUN_VIEW_FILE_BUDGET = MAX_CHAT_REPLY - 1024 * 1024
RETENTION_SECONDS = 7 * 24 * 3600
MAX_STORE_BYTES = 2 * 1024 * 1024 * 1024

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
IMAGE_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp", "image/heic")
DOCUMENT_TYPES = ("application/pdf", "text/plain", "text/markdown", "text/csv", "application/json",
                  "application/rtf", DOCX, XLSX, PPTX)
REPLY_FILE_TYPES = IMAGE_TYPES + DOCUMENT_TYPES
_EXTENSIONS = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp",
               "image/heic": ".heic", "application/pdf": ".pdf", "text/plain": ".txt",
               "text/markdown": ".md", "text/csv": ".csv", "application/json": ".json",
               "application/rtf": ".rtf", DOCX: ".docx", XLSX: ".xlsx", PPTX: ".pptx"}
# A name's extension only suggests a type; the content decides (``check_file``).
_BY_EXTENSION = {ext: media for media, ext in _EXTENSIONS.items()} | {
    ".jpeg": "image/jpeg", ".heif": "image/heic", ".markdown": "text/markdown", ".text": "text/plain"}
_OOXML_MAIN = {
    DOCX: "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
    XLSX: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
    PPTX: "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml",
}
_HYPERLINK_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink"
_PDF_ACTIVE = (b"/JavaScript", b"/JS", b"/Launch", b"/EmbeddedFiles", b"/RichMedia", b"/XFA")


class ReplyFileRefused(ValueError):
    """A file Vault will not send. ``code`` is Link's word (C-FILES.3): ``type_refused``,
    ``too_large``, ``rate_limited`` (a fifth file) or ``invalid_input``; ``reason`` is the
    ``type_refused`` reason (``svg``, ``html``, ``macro`` ...) or a short Vault word."""

    def __init__(self, code: str, reason: str, message: str) -> None:
        super().__init__(message)
        self.code, self.reason = code, reason


def _refuse(reason: str, message: str) -> ReplyFileRefused:
    return ReplyFileRefused("type_refused", reason, message)


def is_image(media_type: str) -> bool:
    return media_type in IMAGE_TYPES


def normalize_type(declared: str | None) -> str:
    """Lower case, parameters dropped, ``text/rtf`` as ``application/rtf`` (C-DOCS.2)."""
    bare = str(declared or "").strip().lower().split(";")[0].strip()
    return "application/rtf" if bare == "text/rtf" else bare


def type_from_name(name: str) -> str | None:
    return _BY_EXTENSION.get(Path(str(name or "")).suffix.lower())


def clean_name(raw: str, media_type: str) -> str:
    """No control characters or path separators, at most 128 bytes, the type's extension kept."""
    name = "".join(c for c in str(raw or "") if c.isprintable() and c not in "/\\").strip().lstrip(".")
    ext = _EXTENSIONS.get(media_type, "")
    if not name:
        name = ("image" if is_image(media_type) else "document") + ext
    elif ext and not name.lower().endswith(ext) and type_from_name(name) != media_type:
        name += ext
    encoded = name.encode()
    if len(encoded) > MAX_ATTACHMENT_NAME:
        keep = MAX_ATTACHMENT_NAME - len(ext.encode())
        name = encoded[:keep].decode(errors="ignore") + ext
    return name


def sniff(head: bytes) -> str | None:
    """The image type of the first bytes (C-FILES.5), else None."""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        major = head[8:12]
        size = struct.unpack(">I", head[:4])[0]
        brands = {head[i:i + 4] for i in range(16, min(size, len(head)) - 3, 4)}
        if major in (b"heic", b"heix", b"heim", b"heis") or (major == b"mif1" and b"heic" in brands):
            return "image/heic"
    return None


def _markup(data: bytes) -> str | None:
    """``html`` or ``svg`` when the content is markup, whatever it was declared as."""
    text = data[:1024].lstrip(b"\xef\xbb\xbf").lstrip().lower()
    if text.startswith(b"<?xml"):
        end = text.find(b"?>")
        text = text[end + 2:].lstrip() if end >= 0 else text
        while text.startswith(b"<!--"):
            end = text.find(b"-->")
            text = text[end + 3:].lstrip() if end >= 0 else b""
        if text.startswith(b"<svg") or (text.startswith(b"<!doctype svg")):
            return "svg"
    if text.startswith(b"<svg"):
        return "svg"
    if text.startswith((b"<!doctype html", b"<html")):
        return "html"
    return None


def _executable_or_archive(data: bytes) -> str | None:
    if data.startswith((b"MZ", b"\x7fELF", b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf", b"\xce\xfa\xed\xfe",
                        b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe")):
        return "executable"
    if data.startswith((b"\x1f\x8b", b"7z\xbc\xaf\x27\x1c", b"Rar!\x1a\x07")) or data[257:262] == b"ustar":
        return "archive"
    return None


def _check_text(data: bytes, media_type: str) -> None:
    body = data[3:] if data.startswith(b"\xef\xbb\xbf") else data
    if b"\x00" in body:
        raise _refuse("type_mismatch", "The text contains NUL bytes.")
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        raise _refuse("type_mismatch", "The text is not UTF-8.") from None
    if media_type == "application/json":
        try:
            value = json.loads(text)
        except (ValueError, RecursionError):
            raise _refuse("type_mismatch", "The JSON does not parse.") from None
        if _depth(value) > 64:
            raise _refuse("type_mismatch", "The JSON is nested deeper than 64 levels.")


def _depth(value: Any) -> int:
    stack, deepest = [(value, 1)], 0
    while stack:
        item, level = stack.pop()
        deepest = max(deepest, level)
        if isinstance(item, dict):
            stack.extend((v, level + 1) for v in item.values())
        elif isinstance(item, list):
            stack.extend((v, level + 1) for v in item)
    return deepest


def _check_ooxml(data: bytes, media_type: str) -> None:
    """C-DOCS.2 OOXML rules: the main part type, no macros, ActiveX, OLE objects, external content
    (other than hyperlinks), encrypted or oversized packages."""
    try:
        archive = zipfile.ZipFile(BytesIO(data))
        entries = archive.infolist()
    except (zipfile.BadZipFile, OSError, ValueError):
        raise _refuse("archive", "The Office file is not a readable package.") from None
    if len(entries) > 10_000:
        raise _refuse("zip_bomb", "The package has more than 10,000 entries.")
    total = sum(e.file_size for e in entries)
    packed = sum(e.compress_size for e in entries) or 1
    if total > 200 * 1024 * 1024 or (total > 1024 * 1024 and total / packed > 100):
        raise _refuse("zip_bomb", "The package expands too much.")
    names = set()
    for entry in entries:
        lower = entry.filename.lower()
        if lower in names:
            raise _refuse("archive", "The package names one part twice.")
        names.add(lower)
        if entry.flag_bits & 0x1:
            raise _refuse("archive", "The package is encrypted.")
        if entry.file_size > 1024 * 1024 and entry.file_size / max(entry.compress_size, 1) > 100:
            raise _refuse("zip_bomb", "A part of the package expands too much.")
        base = lower.rsplit("/", 1)[-1]
        if base in ("vbaproject.bin", "vbadata.xml") or lower.endswith((".docm", ".xlsm", ".pptm")):
            raise _refuse("macro", "The Office file contains macros.")
        if "activex" in lower or re.fullmatch(r"oleobject[^/]*\.bin", base):
            raise _refuse("active_content", "The Office file contains embedded active content.")
    if "[content_types].xml" not in names:
        raise _refuse("archive", "The ZIP file is not an Office document.")

    def read(entry: zipfile.ZipInfo) -> str:
        if entry.compress_size > 1024 * 1024 or entry.file_size > 1024 * 1024:
            raise _refuse("zip_bomb", "A package index part is too large.")
        raw = archive.read(entry)
        if b"<!DOCTYPE" in raw or b"<!doctype" in raw or b"<!ENTITY" in raw:
            raise _refuse("type_mismatch", "The package index declares a DTD.")
        try:
            return raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise _refuse("type_mismatch", "The package index is not UTF-8.") from None

    content_types = read(next(e for e in entries if e.filename.lower() == "[content_types].xml"))
    if "macroenabled" in content_types.lower():
        raise _refuse("macro", "The Office file is macro-enabled.")
    if _OOXML_MAIN[media_type] not in content_types:
        raise _refuse("type_mismatch", "The Office file is not the declared kind.")
    for entry in entries:
        if not entry.filename.lower().endswith(".rels"):
            continue
        for rel in re.finditer(r"<Relationship\b[^>]*>", read(entry)):
            tag = rel.group(0)
            if re.search(r"""TargetMode\s*=\s*["']External["']""", tag) and _HYPERLINK_REL not in tag:
                raise _refuse("external_content", "The Office file loads content from outside the file.")


def check_file(declared: str | None, data: bytes, filename: str = "") -> tuple[str, str]:
    """(media type, clean file name) for a file Link carries, else ``ReplyFileRefused``.

    The declared type (or, without one, the name's extension) must match the content."""
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise ReplyFileRefused("invalid_input", "empty", "The file is empty.")
    data = bytes(data)
    media_type = normalize_type(declared) or type_from_name(filename) or sniff(data[:512]) or ""
    markup = _markup(data)
    if media_type == "image/svg+xml" or markup == "svg":
        raise _refuse("svg", "SVG files are never sent.")
    if media_type in ("text/html", "application/xhtml+xml") or markup == "html":
        raise _refuse("html", "HTML files are never sent.")
    if media_type in ("application/vnd.ms-word.document.macroenabled.12",
                      "application/vnd.ms-excel.sheet.macroenabled.12",
                      "application/vnd.ms-powerpoint.presentation.macroenabled.12"):
        raise _refuse("macro", "Macro-enabled Office files are never sent.")
    bad = _executable_or_archive(data)
    if bad:
        raise _refuse(bad, "Programs and archives are never sent.")
    if media_type not in REPLY_FILE_TYPES:
        if data.startswith(b"PK\x03\x04"):
            raise _refuse("archive", "ZIP archives are never sent.")
        raise _refuse("unsupported", "Link carries PNG, JPEG, GIF, WebP, HEIC, PDF, text, Markdown, CSV, "
                                     "JSON, RTF, DOCX, XLSX and PPTX files only.")
    limit = MAX_REPLY_IMAGE_BYTES if is_image(media_type) else MAX_REPLY_DOCUMENT_BYTES
    if len(data) > limit:
        raise ReplyFileRefused("too_large", "file_too_large",
                               f"The file is over Link's limit of {limit // (1024 * 1024)} MiB.")
    if is_image(media_type):
        if sniff(data[:512]) != media_type:
            raise _refuse("type_mismatch", f"The file is not a {media_type} image.")
    elif media_type == "application/pdf":
        if not data.startswith(b"%PDF-"):
            raise _refuse("type_mismatch", "The file is not a PDF.")
        if any(re.search(re.escape(name) + rb"(?![A-Za-z0-9])", data) for name in _PDF_ACTIVE):
            raise _refuse("active_content", "The PDF contains scripts, launch actions or embedded files.")
    elif media_type == "application/rtf":
        if not data.startswith(b"{\\rtf1"):
            raise _refuse("type_mismatch", "The file is not RTF.")
        if b"\\object" in data or b"\\objdata" in data:
            raise _refuse("active_content", "The RTF file contains embedded objects.")
    elif media_type in _OOXML_MAIN:
        if not data.startswith(b"PK\x03\x04"):
            raise _refuse("type_mismatch", "The file is not an Office document.")
        _check_ooxml(data, media_type)
    else:
        _check_text(data, media_type)
    return media_type, clean_name(filename, media_type)


def encoded_length(size: int) -> int:
    return 4 * ((size + 2) // 3)


@dataclass(frozen=True, slots=True)
class StoredFile:
    index: int
    media_type: str
    filename: str
    bytes: int
    sha256: str

    def describe(self) -> dict[str, Any]:
        return {"filename": self.filename, "media_type": self.media_type, "bytes": self.bytes,
                "kind": "image" if is_image(self.media_type) else "document",
                "older_phones_see_it": is_image(self.media_type) and self.media_type != "image/heic"
                                       and self.bytes <= MAX_INLINE_DATA}


class ReplyFileStore:
    """Files the agent attached to one turn's reply, kept on disk until Link reads the run."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)
        self._lock = Lock()

    @staticmethod
    def _key(user_id: str, workspace_id: str, conversation_id: str, turn_id: str) -> str:
        return sha256("\0".join((user_id, workspace_id, conversation_id, turn_id)).encode()).hexdigest()[:40]

    def _dir(self, *ids: str) -> Path:
        return self.root / self._key(*ids)

    def _ensure_root(self) -> None:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)

    def _index(self, folder: Path) -> list[StoredFile]:
        try:
            raw = json.loads((folder / "index.json").read_text())
        except (OSError, ValueError):
            return []
        return [StoredFile(**item) for item in raw if isinstance(item, dict)]

    def list(self, user_id: str, workspace_id: str, conversation_id: str, turn_id: str) -> list[StoredFile]:
        return self._index(self._dir(user_id, workspace_id, conversation_id, turn_id))

    def add(self, user_id: str, workspace_id: str, conversation_id: str, turn_id: str, *,
            data: bytes, media_type: str | None, filename: str = "") -> StoredFile:
        """Check and keep one file for the turn's reply. Raises ``ReplyFileRefused``."""
        media_type, name = check_file(media_type, data, filename)
        with self._lock:
            self._ensure_root()
            self._prune()
            folder = self._dir(user_id, workspace_id, conversation_id, turn_id)
            files = self._index(folder)
            if len(files) >= MAX_REPLY_FILES:
                raise ReplyFileRefused("rate_limited", "too_many_files",
                                       f"A reply carries at most {MAX_REPLY_FILES} files.")
            if sum(f.bytes for f in files) + len(data) > MAX_REPLY_FILES_TOTAL:
                raise ReplyFileRefused("too_large", "reply_too_large", "The reply's files are over 100 MiB.")
            if sum(encoded_length(f.bytes) for f in files) + encoded_length(len(data)) > RUN_VIEW_FILE_BUDGET:
                raise ReplyFileRefused(
                    "too_large", "reply_too_large",
                    "The reply's files do not fit in one Link reply (about 10 MiB of files in total over this "
                    "connection). Send fewer or smaller files.")
            folder.mkdir(mode=0o700, exist_ok=True)
            stored = StoredFile(index=len(files), media_type=media_type, filename=name, bytes=len(data),
                                sha256=sha256(data).hexdigest())
            path = folder / f"{stored.index}.bin"
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            index_tmp = folder / "index.json.part"
            fd = os.open(index_tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as handle:
                json.dump([_asdict(f) for f in files + [stored]], handle)
            os.replace(index_tmp, folder / "index.json")
            return stored

    def read(self, user_id: str, workspace_id: str, conversation_id: str, turn_id: str,
             stored: StoredFile) -> bytes | None:
        path = self._dir(user_id, workspace_id, conversation_id, turn_id) / f"{stored.index}.bin"
        try:
            data = path.read_bytes()
        except OSError:
            return None
        return data if sha256(data).hexdigest() == stored.sha256 else None

    def _prune(self) -> None:
        """Drop turns older than the retention, then the oldest while over the store's size."""
        try:
            folders = [p for p in self.root.iterdir() if p.is_dir()]
        except OSError:
            return
        now, keep = time.time(), []
        for folder in folders:
            try:
                mtime = folder.stat().st_mtime
            except OSError:
                continue
            if now - mtime > RETENTION_SECONDS:
                shutil.rmtree(folder, ignore_errors=True)
            else:
                size = sum(f.stat().st_size for f in folder.iterdir() if f.is_file())
                keep.append((mtime, size, folder))
        total = sum(size for _, size, _ in keep)
        for _, size, folder in sorted(keep):
            if total <= MAX_STORE_BYTES:
                break
            shutil.rmtree(folder, ignore_errors=True)
            total -= size


def _asdict(stored: StoredFile) -> dict[str, Any]:
    return {"index": stored.index, "media_type": stored.media_type, "filename": stored.filename,
            "bytes": stored.bytes, "sha256": stored.sha256}


def output_file(media_type: str, filename: str, data: bytes) -> dict[str, Any]:
    """One Front Door ``output_file`` item (the form companion_http reads from ``files[]``)."""
    return {"type": "output_file", "media_type": media_type, "filename": filename,
            "data_base64": base64.b64encode(data).decode("ascii")}


def dropped_note(count: int) -> str:
    return ("(One file could not be sent with this reply.)" if count == 1
            else f"({count} files could not be sent with this reply.)")


def add_run_view_files(store: ReplyFileStore | None, body: dict[str, Any], *, user_id: str, workspace_id: str,
                       conversation_id: str, turn_id: str) -> int:
    """Put the turn's files in a completed run view's ``files[]``. Files that are missing or would
    push the run view over Link's reply bound are left out, and the reply text then says so, so the
    text never claims more than Link receives. Returns how many were left out."""
    if store is None:
        return 0
    stored = store.list(user_id, workspace_id, conversation_id, turn_id)
    if not stored:
        return 0
    base = len(json.dumps(body, ensure_ascii=False).encode()) + 512
    items, used, dropped = [], 0, 0
    for item in stored[:MAX_REPLY_FILES]:
        data = store.read(user_id, workspace_id, conversation_id, turn_id, item)
        size = encoded_length(len(data)) + len(item.filename.encode()) + 96 if data is not None else 0
        if data is None or base + used + size > MAX_CHAT_REPLY:
            dropped += 1
            continue
        items.append(output_file(item.media_type, item.filename, data))
        used += size
    dropped += max(0, len(stored) - MAX_REPLY_FILES)
    if items:
        body["files"] = items
    if dropped:
        note = dropped_note(dropped)
        body["text"] = f"{body.get('text') or ''}\n\n{note}".strip()
        if isinstance(body.get("messages"), list):
            body["messages"] = list(body["messages"]) + [{"text": note}]
    return dropped
