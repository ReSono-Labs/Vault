"""Link reply files over the real composed Vault: a Link chat turn generates an image with the
connected OpenAI key (the provider call is faked), the run view carries it in files[] in Link's
output_file form, and the Front Door capabilities advertise files_out and image_generation."""
import base64
import json
from types import SimpleNamespace as NS

from tests.support.genui_conversation import call, finish
from tests.support.link_companion_chat import _chat, _pair, _run

PIXEL = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")


class Answer:
    def __init__(self, value):
        self.value = value

    def raise_for_status(self):
        pass

    def json(self):
        return self.value


def test_link_turn_generates_an_image_and_the_run_view_carries_it(mounted):
    m = mounted
    m.app._conversation_runtime.memories._embedder_factory = None
    reply_files = m.app._conversation_runtime.link_reply_files
    requests = []

    def post(url, **kwargs):
        requests.append((url, kwargs["json"], kwargs["headers"]["Authorization"]))
        return Answer({"data": [{"b64_json": PIXEL}]})

    reply_files.generator._post = post
    seen = {}

    async def runner(**kwargs):
        names = {tool.name for tool in kwargs["function_tools"]}
        seen["tools"] = names
        tool, raw = call(kwargs, "r1", "call-image", "reply_generate_image", {"prompt": "a blue square"})
        seen["result"] = json.loads(await tool.on_invoke_tool(NS(tool_call_id="call-image"), raw))
        return finish(kwargs, "Here is the image I attached.")

    m.app._conversation_runtime.runner = runner
    token, _ = _pair(m)
    capabilities = m.app.handle(method="GET", target="/link/v1/capabilities",
                                headers={"Authorization": f"Bearer {token}"})
    assert capabilities.status_code == 200
    assert capabilities.payload["features"]["files_out"] is True
    assert capabilities.payload["features"]["image_generation"] is True

    session = _chat(m, "POST", "sessions", token, {}).payload["id"]
    sent = _chat(m, "POST", f"sessions/{session}/messages", token, {"text": "draw a blue square",
                                                                   "client_message_id": "image-1"})
    assert sent.status_code == 202
    view = _run(m, token, sent.payload["run_id"])
    assert {"reply_generate_image", "reply_attach_file"} <= seen["tools"]
    assert seen["result"]["structuredContent"]["attached"] is True, seen["result"]
    assert requests[0][0] == "https://api.openai.com/v1/images/generations"
    assert requests[0][1]["output_format"] == "png" and requests[0][2] == "Bearer sk-synthetic-test-only"
    assert view["state"] == "completed" and view["session_id"] == session
    assert view["text"] == "Here is the image I attached."
    assert view["files"] == [{"type": "output_file", "media_type": "image/png", "filename": "generated-image.png",
                              "data_base64": PIXEL}]
    assert base64.b64decode(view["files"][0]["data_base64"]).startswith(b"\x89PNG")


def test_a_browser_turn_cannot_attach_files(mounted):
    m = mounted
    from app.vault_runtime.link_companion.reply_file_tools import GENERATE_TOOL
    from app.vault_runtime.system_agents.inventory import AgentKind
    from app.vault_runtime.tools.definitions import ToolInvocationContext
    definition = m.app._conversation_runtime.catalog.definition(GENERATE_TOOL)
    context = ToolInvocationContext(agent=AgentKind.VOICE, user_id=m.principal.user_id,
                                    workspace_id=m.principal.workspace_id, tool_call_id="call-x",
                                    local_session_id=m.principal.session_id, conversation_id="not-a-link-chat",
                                    turn_id="not-a-link-turn")
    result = definition.handler(context, {"prompt": "x"})
    assert result.is_error and result.structured_content == {"attached": False}
