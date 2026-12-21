"""Link reply files (SHAREDUX C-FILES, C-DOCS, C-IMAGEGEN): the run view's files[], the limits,
the dropped case, the reply file tools and the capabilities with and without an image account.

Link's shapes, copied from Link ``integration/app`` 91b59db5:
- ``connector/sdk/vectors/front-door.json`` ``l1-02-files-out-inline-ok-vs-remote-url-refused``
  (the inline ``output_file`` item) and ``imagegen-01/02`` (``features.image_generation``);
- ``connector/chat/engine/tests/reply_files.rs``
  ``a_vault_run_view_with_files_is_read_with_the_reply_bound`` (the companion run view:
  ``state``, ``text``, ``session_id``, ``files[]``);
- ``connector/chat/engine/src/reply_files.rs`` ``output_file_part`` (which fields Link reads).
"""
from __future__ import annotations

import base64
import io
import json
import zipfile
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.vault_runtime.link_companion import front_door
from app.vault_runtime.link_companion.chat import handle_chat
from app.vault_runtime.link_companion.image_generation import ImageGenerator, _image_from_stream, choose_account
from app.vault_runtime.link_companion.reply_file_tools import (
    ATTACH_TOOL, GENERATE_TOOL, LinkReplyFiles, register_reply_file_tools)
from app.vault_runtime.link_companion.reply_files import (
    MAX_CHAT_REPLY, MAX_REPLY_DOCUMENT_BYTES, MAX_REPLY_IMAGE_BYTES, ReplyFileRefused, ReplyFileStore,
    add_run_view_files, check_file)
from app.vault_runtime.system_agents.inventory import AgentKind
from app.vault_runtime.tools.definitions import ToolInvocationContext

# front-door.json l1-02: the kept item (the URL item next to it is refused by Link).
VECTOR_PIXEL = {"type": "output_file", "media_type": "image/png", "filename": "pixel.png",
                "data_base64": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="}
PIXEL = base64.b64decode(VECTOR_PIXEL["data_base64"])
PNG_HEAD = PIXEL[:33]
USER, WORKSPACE = "user-1", "workspace-1"


def png(size: int) -> bytes:
    return PNG_HEAD + b"\0" * (size - len(PNG_HEAD))


def link_reads(item: dict) -> dict | None:
    """Link's ``reply_files::output_file_part`` in Python: inline data wins, then file_id, then url."""
    if isinstance(item.get("data_base64"), str):
        return {"raw": item["data_base64"], "mediaType": item.get("media_type", ""), "filename": item.get("filename", "")}
    return None


def docx(extra: dict[str, bytes] | None = None, rels: str = "", content_types: str | None = None) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", content_types or (
            '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/'
            'content-types"><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-'
            'officedocument.wordprocessingml.document.main+xml"/></Types>'))
        archive.writestr("_rels/.rels", '<?xml version="1.0"?><Relationships>' + rels + "</Relationships>")
        archive.writestr("word/document.xml", "<w:document/>")
        for name, data in (extra or {}).items():
            archive.writestr(name, data)
    return buffer.getvalue()


# --- the run view ------------------------------------------------------------------------------

class FakeStore:
    def __init__(self, conversation_id: str, text: str = "Here is your picture.") -> None:
        self.conversation_id, self.text = conversation_id, text

    def turn_conversation(self, principal, turn_id):
        return self.conversation_id

    def status(self, principal, conversation_id, turn_id):
        return {"state": "completed"}

    def final_text(self, principal, conversation_id, turn_id):
        return self.text

    def turn_cards(self, principal, conversation_id, turn_id):
        return []

    def turn_messages(self, principal, conversation_id, turn_id):
        return [{"text": self.text}]


def run_view(runtime, turn_id: str) -> dict:
    principal = SimpleNamespace(user_id=USER, workspace_id=WORKSPACE)
    status, body = handle_chat(runtime, principal, method="GET", parts=["runs", turn_id], query="",
                               payload={}, respond=lambda s, b: (s, b))
    assert status == 200
    return body


@pytest.fixture()
def store(tmp_path):
    return ReplyFileStore(tmp_path / "link-reply-files")


def test_run_view_files_have_link_output_file_shape(store):
    conversation, turn = str(uuid4()), str(uuid4())
    store.add(USER, WORKSPACE, conversation, turn, data=PIXEL, media_type="image/png", filename="pixel.png")
    runtime = SimpleNamespace(store=FakeStore(conversation), link_reply_files=LinkReplyFiles(store=store))
    body = run_view(runtime, turn)
    # The fields companion_poll needs for a completed reply with files.
    assert body["state"] == "completed" and body["session_id"] == conversation and body["text"]
    assert body["files"] == [VECTOR_PIXEL]
    assert link_reads(body["files"][0]) == {"raw": VECTOR_PIXEL["data_base64"], "mediaType": "image/png",
                                            "filename": "pixel.png"}
    assert len(json.dumps(body).encode()) <= MAX_CHAT_REPLY


def test_run_view_without_files_is_unchanged(store):
    runtime = SimpleNamespace(store=FakeStore(str(uuid4())), link_reply_files=LinkReplyFiles(store=store))
    assert "files" not in run_view(runtime, str(uuid4()))
    assert "files" not in run_view(SimpleNamespace(store=FakeStore(str(uuid4()))), str(uuid4()))


def test_front_door_reply_carries_the_same_output_file_items(store):
    conversation, turn = str(uuid4()), str(uuid4())
    store.add(USER, WORKSPACE, conversation, turn, data=PIXEL, media_type="image/png", filename="pixel.png")
    runtime = SimpleNamespace(store=FakeStore(conversation), link_reply_files=LinkReplyFiles(store=store))
    response = front_door._response(runtime, SimpleNamespace(user_id=USER, workspace_id=WORKSPACE), turn)
    assert response["status"] == "completed"
    assert response["output"][0]["type"] == "message"
    assert response["output"][1] == VECTOR_PIXEL


def test_documents_travel_in_files_too(store):
    conversation, turn = str(uuid4()), str(uuid4())
    pdf = b"%PDF-1.7\n1 0 obj << /Type /Catalog >> endobj\n%%EOF"
    store.add(USER, WORKSPACE, conversation, turn, data=pdf, media_type="application/pdf", filename="report")
    body = {"state": "completed", "text": "The report.", "session_id": conversation}
    add_run_view_files(store, body, user_id=USER, workspace_id=WORKSPACE, conversation_id=conversation, turn_id=turn)
    assert body["files"][0]["media_type"] == "application/pdf" and body["files"][0]["filename"] == "report.pdf"
    assert base64.b64decode(body["files"][0]["data_base64"]) == pdf


# --- limits ------------------------------------------------------------------------------------

def test_size_limits_per_type():
    assert check_file("image/png", png(MAX_REPLY_IMAGE_BYTES))[0] == "image/png"
    with pytest.raises(ReplyFileRefused) as refused:
        check_file("image/png", png(MAX_REPLY_IMAGE_BYTES + 1))
    assert refused.value.code == "too_large"
    text = b"a" * MAX_REPLY_DOCUMENT_BYTES
    assert check_file("text/plain", text)[0] == "text/plain"
    with pytest.raises(ReplyFileRefused) as refused:
        check_file("text/plain", text + b"a")
    assert refused.value.code == "too_large"


def test_four_files_per_reply_and_the_inline_budget(store):
    conversation, turn = str(uuid4()), str(uuid4())
    for index in range(4):
        store.add(USER, WORKSPACE, conversation, turn, data=PIXEL, media_type="image/png", filename=f"{index}.png")
    with pytest.raises(ReplyFileRefused) as refused:
        store.add(USER, WORKSPACE, conversation, turn, data=PIXEL, media_type="image/png", filename="5.png")
    assert refused.value.code == "rate_limited"
    # Inline over the companion wire: the files must fit Link's 15 MiB run view.
    other = str(uuid4())
    store.add(USER, WORKSPACE, conversation, other, data=png(6 * 1024 * 1024), media_type="image/png")
    with pytest.raises(ReplyFileRefused) as refused:
        store.add(USER, WORKSPACE, conversation, other, data=png(6 * 1024 * 1024), media_type="image/png")
    assert refused.value.code == "too_large" and refused.value.reason == "reply_too_large"
    assert len(store.list(USER, WORKSPACE, conversation, other)) == 1


def test_store_files_are_private(store):
    stored = store.add(USER, WORKSPACE, "c", "t", data=PIXEL, media_type="image/png")
    folder = store._dir(USER, WORKSPACE, "c", "t")
    assert store.root.stat().st_mode & 0o777 == 0o700 and folder.stat().st_mode & 0o777 == 0o700
    assert (folder / f"{stored.index}.bin").stat().st_mode & 0o777 == 0o600
    assert store.list(USER, WORKSPACE, "c", "other-turn") == []


# --- types (checked by content; never SVG or HTML) ---------------------------------------------

@pytest.mark.parametrize(("declared", "data", "reason"), [
    ("image/svg+xml", b"<svg xmlns='http://www.w3.org/2000/svg'/>", "svg"),
    ("image/png", b"  <svg xmlns='x'>", "svg"),
    ("image/png", b"<?xml version='1.0'?><svg>", "svg"),
    (None, b"<svg/>", "svg"),
    ("text/html", b"<p>hi</p>", "html"),
    ("text/plain", b"<!DOCTYPE html><html></html>", "html"),
    ("text/markdown", b"\n  <html><script>x</script>", "html"),
    ("image/jpeg", PIXEL, "type_mismatch"),
    ("image/tiff", b"II*\0", "unsupported"),
    ("application/octet-stream", b"\x7fELF\x02\x01", "executable"),
    ("application/pdf", b"MZ\x90\0", "executable"),
    ("application/zip", b"PK\x03\x04plain", "archive"),
    ("application/pdf", b"%PDF-1.4 /OpenAction << /S /JavaScript /JS (app.alert(1)) >>", "active_content"),
    ("application/rtf", b"{\\rtf1 {\\object\\objemb}}", "active_content"),
    ("application/json", b"{not json", "type_mismatch"),
    ("text/plain", b"caf\xe9", "type_mismatch"),
])
def test_refused_types(declared, data, reason):
    with pytest.raises(ReplyFileRefused) as refused:
        check_file(declared, data)
    assert refused.value.code == "type_refused" and refused.value.reason == reason


def test_office_rules():
    docx_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    assert check_file(docx_type, docx(), "notes.docx") == (docx_type, "notes.docx")
    hyperlink = ('<Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
                 'hyperlink" Target="https://example.com" TargetMode="External"/>')
    assert check_file(docx_type, docx(rels=hyperlink))[0] == docx_type
    cases = [
        (docx({"word/vbaProject.bin": b"x"}), "macro"),
        (docx({"word/activeX/activeX1.xml": b"<x/>"}), "active_content"),
        (docx(rels='<Relationship Id="r2" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
                   'relationships/image" Target="https://example.com/a.png" TargetMode="External"/>'),
         "external_content"),
        (docx(content_types="<Types/>"), "type_mismatch"),
    ]
    for data, reason in cases:
        with pytest.raises(ReplyFileRefused) as refused:
            check_file(docx_type, data)
        assert refused.value.reason == reason, reason
    with pytest.raises(ReplyFileRefused) as refused:
        check_file("application/pdf", docx())
    assert refused.value.reason == "type_mismatch"


def test_accepted_types_and_names():
    heic = b"\0\0\0\x18ftypheic\0\0\0\0mif1heic" + b"\0" * 16
    assert check_file("image/heic", heic)[0] == "image/heic"
    assert check_file(None, PIXEL, "") == ("image/png", "image.png")
    assert check_file("application/json", b'{"a": [1, 2]}', "data")[1] == "data.json"
    assert check_file("text/csv", b"a,b\n1,2\n", "../../etc/x\x07.csv")[1] == "etcx.csv"
    assert len(check_file("image/png", PIXEL, "n" * 300)[1].encode()) <= 128


# --- the dropped case --------------------------------------------------------------------------

def test_a_file_that_no_longer_fits_is_left_out_and_the_text_says_so(store):
    conversation, turn = str(uuid4()), str(uuid4())
    store.add(USER, WORKSPACE, conversation, turn, data=png(9 * 1024 * 1024), media_type="image/png", filename="big.png")
    store.add(USER, WORKSPACE, conversation, turn, data=PIXEL, media_type="image/png", filename="small.png")
    body = {"state": "completed", "session_id": conversation, "text": "x" * (5 * 1024 * 1024),
            "messages": [{"text": "x"}]}
    dropped = add_run_view_files(store, body, user_id=USER, workspace_id=WORKSPACE, conversation_id=conversation,
                                 turn_id=turn)
    assert dropped == 1
    assert [f["filename"] for f in body["files"]] == ["small.png"]
    assert body["text"].endswith("(One file could not be sent with this reply.)")
    assert body["messages"][-1] == {"text": "(One file could not be sent with this reply.)"}
    assert len(json.dumps(body).encode()) <= MAX_CHAT_REPLY


def test_a_damaged_file_is_left_out(store):
    conversation, turn = str(uuid4()), str(uuid4())
    stored = store.add(USER, WORKSPACE, conversation, turn, data=PIXEL, media_type="image/png")
    (store._dir(USER, WORKSPACE, conversation, turn) / f"{stored.index}.bin").write_bytes(b"changed")
    body = {"state": "completed", "session_id": conversation, "text": "Here it is."}
    assert add_run_view_files(store, body, user_id=USER, workspace_id=WORKSPACE, conversation_id=conversation,
                              turn_id=turn) == 1
    assert "files" not in body and "could not be sent" in body["text"]


# --- the tools ---------------------------------------------------------------------------------

class Catalog:
    def __init__(self):
        self.tools = {}

    def register(self, definition):
        self.tools[definition.name] = definition


class Credentials:
    """AI setup without secrets: ``accounts`` and the assistant job, as voice/credentials.py gives them."""

    def __init__(self, accounts, main="openai", method=None):
        self._accounts, self._main, self._method = accounts, main, method

    def accounts(self, principal):
        return self._accounts

    def job_assignment(self, *, user_id, workspace_id, job):
        return {"providerKey": self._main, "authMethod": self._method, "modelKey": "gpt-6"} if self._main else None

    def resolve_api_key(self, principal, provider_key):
        return SimpleNamespace(value="test-key", auth_method="api_key")

    def resolve(self, principal, provider_key, capability=None, *, auth_method=None):
        return SimpleNamespace(value="test-token", auth_method=auth_method)


def account(provider, method="api_key", api=True, oauth=False):
    return {"providerKey": provider, "authMethod": method, "apiKeyConnected": api, "oauthConnected": oauth}


class Response:
    def __init__(self, value):
        self.value = value

    def raise_for_status(self):
        pass

    def json(self):
        return self.value


def context(turn_id="turn-1", conversation_id="conv-1"):
    return ToolInvocationContext(agent=AgentKind.VOICE, user_id=USER, workspace_id=WORKSPACE, tool_call_id="call-1",
                                 local_session_id="session-1", conversation_id=conversation_id, turn_id=turn_id)


def tools(store, *, link_turn=True, generator=None, files=None):
    catalog = Catalog()
    register_reply_file_tools(catalog=catalog, store=store, is_link_turn=lambda _c: link_turn,
                              linked=lambda _u, _w: True, workspace_files=files, generator=generator)
    return catalog.tools


def test_generated_image_is_attached_and_the_request_asks_for_png(store):
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs["json"]))
        return Response({"data": [{"b64_json": VECTOR_PIXEL["data_base64"]}]})

    generator = ImageGenerator(credentials=Credentials([account("openai")]), post=post)
    result = tools(store, generator=generator)[GENERATE_TOOL].handler(context(), {"prompt": "a red dot"})
    assert not result.is_error and result.structured_content["attached"] is True
    assert "Attached" in result.text and result.structured_content["provider"] == "OpenAI"
    assert calls[0][0] == "https://api.openai.com/v1/images/generations"
    assert calls[0][1]["output_format"] == "png" and calls[0][1]["prompt"] == "a red dot"
    assert store.list(USER, WORKSPACE, "conv-1", "turn-1")[0].media_type == "image/png"


def test_a_generated_svg_is_never_attached_and_the_agent_is_told(store):
    svg = base64.b64encode(b"<svg xmlns='http://www.w3.org/2000/svg'/>").decode()
    generator = ImageGenerator(credentials=Credentials([account("xai")], main="xai"),
                               post=lambda url, **kw: Response({"data": [{"b64_json": svg}]}))
    result = tools(store, generator=generator)[GENERATE_TOOL].handler(context(), {"prompt": "logo"})
    assert result.is_error and result.structured_content["attached"] is False
    assert result.text.startswith("Not attached") and "do not say it was" in result.text
    assert store.list(USER, WORKSPACE, "conv-1", "turn-1") == []
    body = {"state": "completed", "session_id": "conv-1", "text": "No image this time."}
    add_run_view_files(store, body, user_id=USER, workspace_id=WORKSPACE, conversation_id="conv-1", turn_id="turn-1")
    assert "files" not in body


def test_tools_refuse_turns_that_did_not_come_from_link(store):
    generator = ImageGenerator(credentials=Credentials([account("openai")]),
                               post=lambda url, **kw: pytest.fail("no provider call for a non-Link turn"))
    registered = tools(store, link_turn=False, generator=generator)
    for name, arguments in ((GENERATE_TOOL, {"prompt": "x"}), (ATTACH_TOOL, {"fileKey": "a.png"})):
        result = registered[name].handler(context(), arguments)
        assert result.is_error and "Do not say a file was sent" in result.text
    assert all(d.conversation_only and d.audiences == {AgentKind.VOICE} for d in registered.values())


def test_attach_a_vault_file(store):
    entry = SimpleNamespace(path="Photos/dot.png", kind="file", sizeBytes=len(PIXEL))

    class Files:
        def list_directory(self, **kwargs):
            assert kwargs["directory"] == "Photos"
            return SimpleNamespace(entries=[entry])

        def read_file_bytes(self, **kwargs):
            return "dot.png", "image/png", PIXEL

    registered = tools(store, files=Files())
    result = registered[ATTACH_TOOL].handler(context(), {"fileKey": "Photos/dot.png"})
    assert result.structured_content == {"attached": True, "filename": "dot.png", "media_type": "image/png",
                                         "bytes": len(PIXEL), "kind": "image", "older_phones_see_it": True,
                                         "source": "vault_file"}
    missing = registered[ATTACH_TOOL].handler(context(), {"fileKey": "Photos/none.png"})
    assert missing.is_error and missing.structured_content["attached"] is False


# --- image accounts and capabilities -----------------------------------------------------------

def test_choose_account_follows_ai_setup():
    pick = lambda creds: choose_account(creds, user_id=USER, workspace_id=WORKSPACE)
    assert pick(Credentials([account("openai")])).auth_method == "api_key"
    chatgpt = pick(Credentials([account("openai", "chatgpt_oauth", api=False, oauth=True)], method="chatgpt_oauth"))
    assert (chatgpt.provider_key, chatgpt.auth_method, chatgpt.model) == ("openai", "chatgpt_oauth", None)
    # The main assistant on a provider without images: the first connected OpenAI, Gemini, xAI.
    fallback = pick(Credentials([account("anthropic"), account("xai"), account("gemini")], main="anthropic"))
    assert fallback.provider_key == "gemini"
    assert pick(Credentials([account("xai"), account("gemini")], main="xai")).provider_key == "xai"
    assert pick(Credentials([account("anthropic")], main="anthropic")) is None
    assert pick(Credentials([])) is None


def test_a_selected_chatgpt_sign_in_wins_over_a_stored_api_key():
    # AI setup selects the ChatGPT sign-in but still keeps an API key (2026-12-21: that key had no
    # API credits). Images follow the selected sign-in, as the Codex CLI does.
    pick = lambda creds: choose_account(creds, user_id=USER, workspace_id=WORKSPACE)
    both = account("openai", "chatgpt_oauth", api=True, oauth=True)
    assert pick(Credentials([both], main=None)).auth_method == "chatgpt_oauth"
    assert pick(Credentials([both], method="chatgpt_oauth")).auth_method == "chatgpt_oauth"
    # The assistant job pinned to the API key keeps the key; a sign-in that is not connected falls back.
    assert pick(Credentials([both], method="api_key")).auth_method == "api_key"
    assert pick(Credentials([account("openai", "chatgpt_oauth", api=True, oauth=False)], main=None)
                ).auth_method == "api_key"
    assert pick(Credentials([account("openai", "api_key", api=True, oauth=True)], main=None)).auth_method == "api_key"


def test_a_provider_refusal_logs_the_error_code_but_not_the_body(store, caplog):
    import httpx
    request = httpx.Request("POST", "https://api.openai.com/v1/images/generations")
    body = {"error": {"message": "You have no credits remaining. org-secret-detail", "type": "insufficient_quota",
                      "param": None, "code": "credit_balance_exhausted"}}

    def post(url, **kwargs):
        return httpx.Response(429, json=body, request=request)

    generator = ImageGenerator(credentials=Credentials([account("openai")]), post=post)
    with caplog.at_level("WARNING"):
        result = tools(store, generator=generator)[GENERATE_TOOL].handler(context(), {"prompt": "a red dot"})
    assert result.is_error and result.structured_content["attached"] is False
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert ("link_image_generation_failed provider=openai method=api_key HTTPStatusError status=429 "
            "type=insufficient_quota code=credit_balance_exhausted") in logged
    assert "org-secret-detail" not in logged and "no credits" not in logged


def test_capabilities_with_and_without_an_image_account():
    without = front_door.capabilities(images=True, files_out=True, image_generation=False)
    assert without["features"]["files_out"] is True and "image_generation" not in without["features"]
    with_account = front_door.capabilities(images=True, files_out=True, image_generation=True)
    assert with_account["features"]["image_generation"] is True
    legacy = front_door.capabilities(images=True)
    assert legacy["features"]["files_out"] is False and "image_generation" not in legacy["features"]
    store = ReplyFileStore("/nonexistent")
    assert LinkReplyFiles(store=store).image_generation(USER, WORKSPACE) is False
    yes = LinkReplyFiles(store=store, generator=ImageGenerator(credentials=Credentials([account("gemini")], main="gemini")))
    no = LinkReplyFiles(store=store, generator=ImageGenerator(credentials=Credentials([account("anthropic")], main="anthropic")))
    assert yes.image_generation(USER, WORKSPACE) is True and no.image_generation(USER, WORKSPACE) is False


def test_capabilities_route_reports_the_flags():
    from app.vault_runtime.local_api.routes import link_companion as routes
    source = open(routes.__file__).read()
    assert "files_out=reply_files is not None" in source and "reply_files.image_generation(" in source


def test_chatgpt_stream_image_is_read():
    lines = ["data: " + json.dumps({"type": "response.output_item.done",
                                    "item": {"type": "image_generation_call", "result": VECTOR_PIXEL["data_base64"]}}),
             "data: " + json.dumps({"type": "response.completed", "response": {"output": [], "usage": {}}})]
    data, _final = _image_from_stream(lines)
    assert data == PIXEL
