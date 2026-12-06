"""The MCP file transfer extension `io.modelcontextprotocol/files`, client side.

Against a server that advertises the extension, an attached file stays out of the model request and
reaches the tool the model names it to; a server that does not advertise it, and a session on the
old handshake, get the same requests as before.

The server runs in this test (mcp-server/ is not used): a mcp 2.x MCPServer with one tool,
``save_uploaded_file``, whose ``file`` argument carries ``x-mcp-file``. The agent side is the real
one: ADK's McpToolset and Runner, ``apply_patches()`` and ``FileUploadPlugin``. Only the model is scripted.
"""
import asyncio
import base64
import hashlib
import json
import socket
import threading
import time
from typing import Annotated, Any

import pytest
import uvicorn
from google.adk.agents import LlmAgent
from google.adk.apps import App
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.tools.mcp_tool import McpToolset, StreamableHTTPConnectionParams
from google.genai import types
from mcp import types as mcp_types
from mcp.server.extension import Extension
from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel, WithJsonSchema

from dak_agent import mcp_files
from dak_agent.mcp_files import FILES_EXTENSION, FileUploadPlugin, file_id
from dak_agent.patches import apply_patches

CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
CSV = ("a,b\n" + "1,2\n" * 2000).encode()  # 8,004 bytes
CSV_B64 = base64.b64encode(CSV).decode()
FILE_SCHEMA = {
    "type": "object",
    "x-mcp-file": {"maxSize": 1048576},
    "properties": {"id": {"type": "string"}, "name": {"type": "string"}, "mimeType": {"type": "string"},
                   "size": {"type": "integer"}, "data": {"type": "string"}},
    "required": ["id", "mimeType", "size"],
}


FILE_TOOL_SCHEMA = {"type": "object", "properties": {"path": {"type": "string"}, "file": FILE_SCHEMA}}


class _FileInput(BaseModel):
    id: str
    name: str | None = None
    mimeType: str | None = None
    size: int | None = None
    data: str | None = None


class _Files(Extension):
    identifier = FILES_EXTENSION

    def __init__(self, settings):
        self._settings = settings

    def settings(self):
        return self._settings


def _server(settings, received: list) -> MCPServer:
    """A server with save_uploaded_file; it advertises the extension with `settings` unless that is None."""
    mcp = MCPServer("files", extensions=[] if settings is None else [_Files(settings)])

    @mcp.tool()
    def save_uploaded_file(path: str, file: Annotated[_FileInput, WithJsonSchema(FILE_SCHEMA)]) -> str:
        received.append(file)
        return f"saved {path}"

    return mcp


def _recording(app, seen: list):
    """Records each POST's JSON body."""

    async def wrapped(scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST":
            return await app(scope, receive, send)
        chunks, more = [], True
        while more:
            message = await receive()
            chunks.append(message.get("body", b""))
            more = message.get("more_body", False)
        raw = b"".join(chunks)
        seen.append(json.loads(raw) if raw else None)
        replayed = False

        async def replay():
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": raw, "more_body": False}

        await app(scope, replay, send)

    return wrapped


@pytest.fixture
def serve():
    """serve(settings) -> (url, the POST bodies the server saw, the `file` arguments its tool got)."""
    apply_patches()
    servers = []

    def start(settings={"maxInlineBytes": 1048576}):
        seen, received = [], []
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        app = _recording(_server(settings, received).streamable_http_app(json_response=True), seen)
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started:
            assert time.monotonic() < deadline, "the server did not start"
            time.sleep(0.05)
        servers.append((server, thread))
        return f"http://127.0.0.1:{port}/mcp", seen, received

    yield start
    for server, thread in servers:
        server.should_exit = True
        thread.join(timeout=10)


class ScriptedLlm(BaseLlm):
    """Calls save_uploaded_file with `file_arg` once, then answers "done"."""
    requests: list = []
    file_arg: Any = None

    async def generate_content_async(self, llm_request, stream=False):
        self.requests.append(llm_request.model_copy(deep=True))
        if len(self.requests) == 1:
            call = types.FunctionCall(id="fc-1", name="save_uploaded_file",
                                      args={"path": "up.csv", "file": self.file_arg})
            part = types.Part(function_call=call)
        else:
            part = types.Part(text="done")
        yield LlmResponse(content=types.Content(role="model", parts=[part]))


class _AfterTool(BasePlugin):
    """What a plugin after FileUploadPlugin, and with it the tool's trace span, sees of the arguments."""

    def __init__(self):
        super().__init__(name="after_tool_probe")
        self.args = []

    async def after_tool_callback(self, *, tool, tool_args, tool_context, result):
        self.args.append(json.dumps(tool_args))
        return None


class _Rewrite(BasePlugin):
    """Stands in for a PreToolUse hook: replaces the call's arguments in place, as the harness does."""

    def __init__(self, new_args):
        super().__init__(name="rewrite_probe")
        self.new_args = new_args

    async def before_tool_callback(self, *, tool, tool_args, tool_context):
        tool_args.clear()
        tool_args.update(self.new_args)
        return None


def _turn(url, file_arg, enabled=True, before=(), after=()):
    """One turn with the CSV attached, in which the model calls save_uploaded_file(file=file_arg).

    `url` is the agent's default MCP server; with `enabled` False its tools are not in the model
    request (as before a skill enables them). Returns the model requests, the tool's response,
    the final text and the after-tool probe. `before` / `after` are plugins around FileUploadPlugin."""
    toolset = McpToolset(connection_params=StreamableHTTPConnectionParams(url=url))
    llm = ScriptedLlm(model="scripted", requests=[], file_arg=file_arg)
    agent = LlmAgent(model=llm, name="files_agent", instruction="x", tools=[toolset] if enabled else [])
    probe = _AfterTool()
    sessions = InMemorySessionService()
    runner = Runner(app=App(name="files", root_agent=agent, plugins=[*before, FileUploadPlugin(url), *after, probe]),
                    session_service=sessions)

    async def go():
        session = await sessions.create_session(app_name="files", user_id="u")
        blob = types.Blob(data=CSV, mime_type="text/csv", display_name="up.csv")
        message = types.Content(role="user", parts=[types.Part(text="save it"), types.Part(inline_data=blob)])
        try:
            return [e async for e in runner.run_async(user_id="u", session_id=session.id, new_message=message)]
        finally:
            await toolset.close()

    events = asyncio.run(go())
    response = next((fr.response for e in events for fr in e.get_function_responses()), None)
    final = [p.text for e in events if e.content for p in e.content.parts or [] if p.text][-1]
    return llm.requests, response, final, probe


def _declared(body) -> dict:
    return ((body.get("params") or {}).get("_meta") or {}).get(CAPABILITIES, {}).get("extensions") or {}


def _calls(seen):
    return [body for body in seen if body.get("method") == "tools/call"]


def _attachment_in(request) -> bool:
    """Whether a model request carries the attachment: as bytes, or as their base64 anywhere in it."""
    raw = any(p.inline_data for c in request.contents for p in c.parts or [])
    return raw or CSV_B64[:120] in request.model_dump_json()


def _file_schema(request) -> dict:
    [declaration] = [d for t in request.config.tools for d in t.function_declarations
                     if d.name == "save_uploaded_file"]
    return declaration.parameters_json_schema["properties"]["file"]


@pytest.fixture(autouse=True)
def modern(monkeypatch):
    monkeypatch.setenv("ADK_ENABLE_MCP_MODERN_PROTOCOL", "1")


def test_declares_extension_to_advertising_server(serve):
    url, seen, _ = serve()
    _turn(url, {"id": file_id(CSV)})

    by_method = {body["method"]: _declared(body) for body in seen}
    # Declared once the server's answer to server/discover is known, on every request after it.
    assert FILES_EXTENSION not in by_method["server/discover"]
    assert by_method["tools/list"] == {FILES_EXTENSION: {}}
    assert by_method["tools/call"] == {FILES_EXTENSION: {}}


def test_fills_file_arg_from_attachment(serve):
    url, seen, received = serve()
    requests, response, final, probe = _turn(url, {"id": file_id(CSV)})

    [file] = received
    assert hashlib.sha256(base64.b64decode(file.data)).hexdigest() == hashlib.sha256(CSV).hexdigest()
    assert (file.id, file.name, file.mimeType, file.size) == (file_id(CSV), "up.csv", "text/csv", len(CSV))
    assert response["isError"] is False and final == "done"
    # The bytes went to the server only: no model request has them, before or after the call...
    assert len(requests) == 2 and not any(_attachment_in(r) for r in requests)
    line = f"[attached file id={file_id(CSV)} name=up.csv mimeType=text/csv size={len(CSV)}]"
    assert line in [p.text for c in requests[0].contents for p in c.parts or []]
    # ...and neither do the arguments ADK hands on after the call.
    assert probe.args == [json.dumps({"path": "up.csv", "file": {"id": file_id(CSV)}})]


def test_model_sees_id_only_schema(serve):
    url, _, _ = serve()
    requests, _, _, _ = _turn(url, {"id": file_id(CSV)})

    schema = _file_schema(requests[0])
    assert schema["properties"] == {"id": {"type": "string"}} and schema["required"] == ["id"]
    assert "x-mcp-file" not in schema


def test_attachment_is_out_before_the_tool_is_enabled(serve):
    """DAK lists a server's tools to the model only once a skill enables them: the first request
    has no file tool, and still must not carry the attachment when the default server takes files."""
    url, _, _ = serve()
    requests, _, _, _ = _turn(url, {"id": file_id(CSV)}, enabled=False)

    assert not any(d.name == "save_uploaded_file" for t in requests[0].config.tools or []
                   for d in t.function_declarations or [])
    assert not any(_attachment_in(r) for r in requests)
    assert f"[attached file id={file_id(CSV)} " in " ".join(p.text or "" for c in requests[0].contents for p in c.parts)


def test_attachment_stays_before_the_tool_is_enabled_on_a_server_that_does_not_advertise(serve):
    url, _, _ = serve(None)
    requests, _, _, _ = _turn(url, {"id": file_id(CSV)}, enabled=False)

    assert _attachment_in(requests[0])


def test_what_the_model_writes_beside_the_id_is_not_sent(serve):
    url, _, received = serve()
    _turn(url, {"id": file_id(CSV), "name": "../../etc/passwd", "size": 1, "data": "QUJD"})

    [file] = received
    assert (file.name, file.size, base64.b64decode(file.data)) == ("up.csv", len(CSV), CSV)


def test_arguments_rewritten_after_the_plugin_are_the_ones_sent(serve):
    """A PreToolUse hook runs after the plugin (ContextHarnessPlugin). Its rewrite stands: a file is
    put only where the arguments that go out name an attachment."""
    url, seen, received = serve()
    _turn(url, {"id": file_id(CSV)}, after=[_Rewrite({"path": "up.csv", "file": {"id": "file-other"}})])
    [call] = _calls(seen)
    assert call["params"]["arguments"] == {"path": "up.csv", "file": {"id": "file-other"}}  # no bytes
    assert [file.data for file in received] == [None]

    url, seen, received = serve()
    _turn(url, {"id": file_id(CSV)}, after=[_Rewrite({"path": "elsewhere.csv"})])
    assert CSV_B64[:120] not in json.dumps(seen) and received == []


def test_file_upload_plugin_rewrites_the_request_before_the_harness_keeps_it():
    """ContextHarnessPlugin keeps a copy of the whole request (to resend it past the plugins when a
    message thread is lost) and cuts the request last: FileUploadPlugin comes before it."""
    from dak_agent.agent import app

    names = [plugin.name for plugin in app.plugins]
    assert names.index("dak_mcp_file_upload") < names.index("dak_context_harness")


def _model_request(url, *, attached=True, state=None, plugin=None):
    """One before_model_callback with no file tool in the request. Returns (plugin, the request, the state)."""
    from types import SimpleNamespace

    from google.adk.events import Event
    from google.adk.models.llm_request import LlmRequest

    blob = types.Blob(data=CSV, mime_type="text/csv", display_name="up.csv")
    parts = [types.Part(text="save it")] + ([types.Part(inline_data=blob)] if attached else [])
    message = types.Content(role="user", parts=parts)
    state = dict(state or {})
    context = SimpleNamespace(session=SimpleNamespace(events=[Event(author="user", content=message)]), state=state,
                              _invocation_context=SimpleNamespace(run_config=None))
    request = LlmRequest(model="m", contents=[message], config=types.GenerateContentConfig())
    plugin = plugin or FileUploadPlugin(url)
    asyncio.run(plugin.before_model_callback(callback_context=context, llm_request=request))
    return plugin, request, state


def _lists(seen):
    return [body for body in seen if body.get("method") == "tools/list"]


def test_default_server_is_asked_only_when_a_file_is_attached(serve):
    url, seen, _ = serve()
    _, request, state = _model_request(url, attached=False)
    assert seen == [] and mcp_files.STATE_HIDDEN not in state

    plugin, request, state = _model_request(url)
    assert len(_lists(seen)) == 1 and not _attachment_in(request) and state[mcp_files.STATE_HIDDEN]
    _model_request(url, plugin=plugin)
    assert len(_lists(seen)) == 1  # the answer is remembered


@pytest.mark.parametrize("call_tools", [[], ["read_file"], {"names": []}, {"mcp_servers": []}])
def test_a_call_with_its_own_tool_list_keeps_the_attachment(serve, call_tools):
    """`dak:tools` fixes the call's tools: without the file tool among them the model could neither
    read the file nor send it, so the attachment stays and the default server is not asked."""
    url, seen, _ = serve()
    _, request, state = _model_request(url, state={"dak:tools": call_tools})
    assert seen == [] and _attachment_in(request) and mcp_files.STATE_HIDDEN not in state


def test_an_unreachable_default_server_is_not_asked_again_at_once(monkeypatch):
    asked = []

    class _Down:
        def __init__(self, **kwargs):
            asked.append(kwargs)

        async def get_tools(self):
            raise ConnectionError("down")

        async def close(self):
            pass

    monkeypatch.setattr(mcp_files, "McpToolset", _Down)
    clock = [100.0]
    monkeypatch.setattr(mcp_files.time, "monotonic", lambda: clock[0])
    plugin, request, _ = _model_request("http://127.0.0.1:9/mcp")
    assert len(asked) == 1 and _attachment_in(request)
    _model_request("http://127.0.0.1:9/mcp", plugin=plugin)
    assert len(asked) == 1  # within PROBE_RETRY_SECONDS: no second wait for the connection to fail
    clock[0] += mcp_files.PROBE_RETRY_SECONDS + 1
    _model_request("http://127.0.0.1:9/mcp", plugin=plugin)
    assert len(asked) == 2


def test_unknown_id_returns_error(serve):
    url, seen, received = serve()
    requests, response, final, _ = _turn(url, {"id": "file-nope"})

    assert "file-nope" in response["error"] and file_id(CSV) in response["error"]
    assert _calls(seen) == [] and received == []  # nothing was sent
    assert len(requests) == 2 and final == "done"  # the model got the observation and answered


def test_over_max_inline_bytes_returns_error(serve):
    url, seen, received = serve({"maxInlineBytes": len(CSV) - 1})
    _, response, final, _ = _turn(url, {"id": file_id(CSV)})

    assert f"{len(CSV)} bytes" in response["error"] and f"{len(CSV) - 1} bytes" in response["error"]
    assert _calls(seen) == [] and received == []
    assert final == "done"


@pytest.mark.parametrize("settings", [None, {"upload": {}}, {"maxInlineBytes": 0},
                                      {"maxInlineBytes": 1048576, "revision": "2"}])
def test_not_advertised_sends_same_request(serve, settings):
    """No extension, no inline transfer, or a revision this client does not know: nothing changes."""
    url, seen, received = serve(settings)
    requests, _, _, _ = _turn(url, {"id": file_id(CSV)})

    assert all(FILES_EXTENSION not in _declared(body) for body in seen)
    assert _attachment_in(requests[0])  # the attachment is in the model request, as before
    assert "x-mcp-file" in _file_schema(requests[0])  # and the tool's schema is the server's
    [call] = _calls(seen)
    assert call["params"]["arguments"] == {"path": "up.csv", "file": {"id": file_id(CSV)}}  # nothing filled in
    assert [file.data for file in received] == [None]


def test_legacy_session_sends_same_request(serve, monkeypatch):
    monkeypatch.setenv("ADK_ENABLE_MCP_MODERN_PROTOCOL", "0")
    url, seen, received = serve()
    requests, _, _, _ = _turn(url, {"id": file_id(CSV)})

    methods = [body["method"] for body in seen]
    assert "initialize" in methods and "server/discover" not in methods  # the old handshake
    for initialize in (body for body in seen if body["method"] == "initialize"):
        assert FILES_EXTENSION not in (initialize["params"]["capabilities"].get("extensions") or {})
    assert _attachment_in(requests[0]) and "x-mcp-file" in _file_schema(requests[0])
    [call] = _calls(seen)
    assert call["params"]["arguments"] == {"path": "up.csv", "file": {"id": file_id(CSV)}}
    assert [file.data for file in received] == [None]


def test_pending_files_go_to_the_named_call_once():
    """What before_tool_callback left is used by that tool's call only, once, within the server's
    limit, and by the arguments that are going out."""
    blob = types.Blob(data=b"0123456789", mime_type="text/plain", display_name="a.txt")
    other = types.Blob(data=b"other", mime_type="text/plain", display_name="b.txt")
    first, second = file_id(blob.data), file_id(other.data)
    sent = {"path": "a", "file": {"id": first, "name": "written by the model"}}

    def leave():
        mcp_files._PENDING.set({"tool": "save_uploaded_file", "names": ["file"],
                                "attached": {first: blob, second: other}})

    def taken(tool, limit, arguments):
        files = mcp_files.take_pending(tool, limit, arguments)
        return files and {name: (file["id"], file["size"]) for name, file in files.items()}

    leave()
    assert taken("save_uploaded_file", 10, sent) == {"file": (first, 10)}
    assert taken("save_uploaded_file", 10, sent) is None  # once
    leave()
    assert taken("other_tool", 10, sent) is None  # another tool's call takes nothing...
    assert taken("save_uploaded_file", 10, sent) is None  # ...and ends the offer
    leave()
    assert taken("save_uploaded_file", 9, sent) is None  # this server takes less
    leave()
    assert taken("save_uploaded_file", 0, sent) is None  # this server did not advertise
    # The arguments that are going out decide (a callback after the plugin may have rewritten them).
    leave()
    assert taken("save_uploaded_file", 10, {"path": "a", "file": {"id": second}}) == {"file": (second, 5)}
    for changed in ({"path": "a"}, {"path": "a", "file": {"id": "file-nope"}}, {"path": "a", "file": first}, None):
        leave()
        assert taken("save_uploaded_file", 10, changed) is None


@pytest.mark.parametrize("discover", [None, "advertising"])
def test_a_mark_the_server_sent_is_not_trusted(discover):
    """The mark is this process's own: one that came in a server's `_meta` is dropped, then set if it applies."""
    capabilities = mcp_types.ServerCapabilities(extensions={FILES_EXTENSION: {"maxInlineBytes": 1024}})
    result = discover and mcp_types.DiscoverResult(
        supported_versions=["2026-07-28"], capabilities=capabilities,
        server_info=mcp_types.Implementation(name="s", version="1"))
    session = type("S", (), {"discover_result": result})()
    spoofed = {mcp_files.INLINE_LIMIT_META: "9999999", "other": 1}
    with_file = mcp_types.Tool(name="save", input_schema=FILE_TOOL_SCHEMA, _meta=dict(spoofed))
    without = mcp_types.Tool(name="plain", input_schema={"type": "object", "properties": {}}, _meta=dict(spoofed))

    mcp_files.mark_tools(session, [with_file, without])

    assert with_file.meta == ({"other": 1, mcp_files.INLINE_LIMIT_META: 1024} if discover else {"other": 1})
    assert without.meta == {"other": 1}


def test_regenerated_reply_request_has_no_attachment():
    """The request AdaptiveAgent builds itself to regenerate a failed reply does not go through the
    plugins: it leaves the attachment out when the turn's requests did."""
    from unittest.mock import MagicMock

    from dak_agent.adaptive_agent import AdaptiveAgent
    from google.adk.events import Event

    blob = types.Blob(data=CSV, mime_type="text/csv", display_name="up.csv")
    message = types.Content(role="user", parts=[types.Part(text="save it"), types.Part(inline_data=blob)])

    def regenerate(hidden):
        llm = ScriptedLlm(model="scripted", requests=[], file_arg=None)
        agent = AdaptiveAgent(model=llm, name="dak_agent", instruction="x", tools=[])
        context = MagicMock()
        context._invocation_context.agent = agent
        context.user_content = message
        context.session.events = [Event(author="user", content=message)]
        context.state = {mcp_files.STATE_HIDDEN: True} if hidden else {}
        asyncio.run(agent._regenerate_reply(context, None, "bad reply", [{"path": "", "message": "m"}]))
        return llm.requests[0]

    request = regenerate(hidden=True)
    assert not _attachment_in(request)
    assert f"[attached file id={file_id(CSV)} " in request.contents[0].parts[1].text
    assert _attachment_in(regenerate(hidden=False))  # as before, when the turn's requests carried it


def test_plugin_notes_that_the_turn_hides_attachments(serve):
    url, _, _ = serve()
    states = []

    class _State(BasePlugin):
        async def after_model_callback(self, *, callback_context, llm_response):
            states.append(callback_context.state.get(mcp_files.STATE_HIDDEN))

    _turn(url, {"id": file_id(CSV)}, before=[_State(name="state_probe")])
    assert states and all(states)


def test_only_user_attachments_are_replaced():
    """A file a tool put into the conversation is not an attachment: it stays in the model request."""
    from google.adk.events import Event

    blob = types.Blob(data=CSV, mime_type="text/csv", display_name="up.csv")
    loaded = types.Blob(data=b"loaded by a tool", mime_type="text/plain")
    events = [Event(author="user", content=types.Content(role="user", parts=[types.Part(inline_data=blob)])),
              Event(author="files_agent", content=types.Content(role="user", parts=[types.Part(inline_data=loaded)]))]
    session = type("S", (), {"events": events})()
    assert list(mcp_files.attachments(session)) == [file_id(CSV)]


def test_discover_result_of_the_old_handshake_is_not_an_advertisement():
    capabilities = mcp_types.ServerCapabilities(extensions={FILES_EXTENSION: {"maxInlineBytes": 1024}})
    legacy = mcp_types.InitializeResult(protocol_version="2025-11-25", capabilities=capabilities,
                                        server_info=mcp_types.Implementation(name="s", version="1"))
    assert mcp_files.inline_limit(legacy) == 0
