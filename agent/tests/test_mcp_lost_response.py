"""An MCP tool call that ends without a response reaches the model as ``tool_outcome_unknown``:
the tool may have run, so the model must not read it as a plain failure and repeat it.

Real ``McpToolset``, ``ContextHarnessPlugin`` and ``Runner``; only the MCP server (mcp-server/ is not
used) and the model are fakes. The server's answer to ``tools/call`` is chosen by ``FakeServer.mode``.
"""
import asyncio
import json
import shlex
import socket
import threading
import time
from unittest.mock import MagicMock

import pytest
import uvicorn
from google.adk.agents import LlmAgent
from google.adk.apps.app import App
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.tools.mcp_tool import McpToolset, StreamableHTTPConnectionParams
from google.adk.tools.mcp_tool.mcp_session_manager import MCPSessionManager
from google.adk.tools.mcp_tool.mcp_tool import McpTool
from google.genai import types
from mcp.server.mcpserver import MCPServer
from mcp.types import Tool, ToolAnnotations

from dak_agent.harness import ContextHarnessPlugin, HarnessSettings

OTHER_SERVER_URL = "http://default.invalid/mcp"  # the default server, when the fake one is not it


class FakeServer:
    """An MCP server on a thread. ``mode`` is what it does with a ``tools/call``:
    "answer" runs the tool, "long_error" answers with a JSON-RPC error over the tool-output budget;
    the others never give the client a response."""

    def __init__(self):
        self.mode = "answer"
        self.calls = 0
        self._release = threading.Event()
        mcp = MCPServer("lost")

        @mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
        def look(text: str) -> str:
            return text

        @mcp.tool(annotations=ToolAnnotations(idempotent_hint=True))
        def put(text: str) -> str:
            return text

        @mcp.tool(annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=False))
        def wipe(text: str) -> str:
            return text

        @mcp.tool()
        def send(text: str) -> str:
            if text == "boom":
                raise ValueError("boom")
            return text

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.url = f"http://127.0.0.1:{port}/mcp"
        app = self._wrap(mcp.streamable_http_app(json_response=True))
        self._server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="critical",
                                                     timeout_graceful_shutdown=1))
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 10
        while not self._server.started:
            assert time.monotonic() < deadline, "fake MCP server did not start"
            time.sleep(0.05)

    def stop(self):
        self._release.set()
        self._server.should_exit = True
        self._thread.join(timeout=10)
        assert not self._thread.is_alive()

    def _wrap(self, app):
        async def wrapped(scope, receive, send):
            if scope["type"] != "http" or scope["method"] != "POST":
                return await app(scope, receive, send)
            chunks, more = [], True
            while more:
                message = await receive()
                chunks.append(message.get("body", b""))
                more = message.get("more_body", False)
            raw = b"".join(chunks)
            body = json.loads(raw) if raw else {}
            if body.get("method") == "tools/call":
                self.calls += 1
                if self.mode != "answer":
                    return await self._lose(send, body["id"])

            replayed = False

            async def replay():
                nonlocal replayed
                if replayed:
                    return await receive()
                replayed = True
                return {"type": "http.request", "body": raw, "more_body": False}

            await app(scope, replay, send)

        return wrapped

    async def _lose(self, send, request_id):
        if self.mode == "long_error":
            error = {"code": -32603, "message": "x" * 100_000}
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body",
                        "body": json.dumps({"jsonrpc": "2.0", "id": request_id, "error": error}).encode()})
            return
        if self.mode == "502":
            await send({"type": "http.response.start", "status": 502, "headers": []})
            await send({"type": "http.response.body", "body": b""})
            return
        if self.mode == "silent":
            while not self._release.is_set():
                await asyncio.sleep(0.05)
            return
        if self.mode == "cut":
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"text/event-stream")]})
            await send({"type": "http.response.body", "body": b": started\n\n", "more_body": True})
            await asyncio.sleep(0.1)
        # "disconnect" and "cut": drop the connection. ASGI has no message for that, so reach for
        # the transport behind uvicorn's ``send``.
        send.__self__.transport.abort()
        await asyncio.sleep(0.1)


@pytest.fixture
def server():
    fake = FakeServer()
    yield fake
    fake.stop()


@pytest.fixture(params=["0", "1"], ids=["legacy", "modern"])
def protocol(request, monkeypatch):
    monkeypatch.setenv("ADK_ENABLE_MCP_MODERN_PROTOCOL", request.param)


class OneCallLlm(BaseLlm):
    """Calls one tool, then stops. ``before_call`` runs after the tools were listed."""

    tool: str
    args: dict
    before_call: object = None
    requests: list = []

    async def generate_content_async(self, llm_request, stream=False):
        self.requests.append(llm_request)
        if len(self.requests) == 1:
            if self.before_call:
                await self.before_call()
            part = types.Part(function_call=types.FunctionCall(id="fc-1", name=self.tool, args=self.args))
        else:
            part = types.Part(text="done")
        yield LlmResponse(content=types.Content(role="model", parts=[part]))


def _call(server, tool="send", text="hello", *, default_url=None, stop_first=False):
    """One agent turn that calls ``tool``; the tool result the model's second request carries."""
    toolset = McpToolset(connection_params=StreamableHTTPConnectionParams(url=server.url, sse_read_timeout=1.5))

    async def stop():
        await toolset.close()
        await asyncio.to_thread(server.stop)

    llm = OneCallLlm(model="scripted", tool=tool, args={"text": text}, requests=[],
                     before_call=stop if stop_first else None)
    agent = LlmAgent(model=llm, name="lost_agent", instruction="x", tools=[toolset])
    plugin = ContextHarnessPlugin(HarnessSettings(context_window=8192), "scripted",
                                  default_mcp_url=default_url or server.url)
    sessions = InMemorySessionService()
    runner = Runner(app=App(name="lost", root_agent=agent, plugins=[plugin]), session_service=sessions)

    async def go():
        session = await sessions.create_session(app_name="lost", user_id="u")
        message = types.Content(role="user", parts=[types.Part(text="go")])
        try:
            async for _ in runner.run_async(user_id="u", session_id=session.id, new_message=message):
                pass
        finally:
            await toolset.close()

    asyncio.run(go())
    assert len(llm.requests) == 2
    [response] = [p.function_response for c in llm.requests[1].contents for p in c.parts if p.function_response]
    return response.response


def _assert_unknown(result, tool):
    assert result["observation"] == "tool_outcome_unknown"
    assert result["tool"] == tool
    assert result["error"].startswith(("MCP tool execution failed: ",
                                       "Unexpected error during MCP tool execution: "))
    assert "may have already run" in result["hint"]
    assert "before calling it again" in result["hint"]


@pytest.mark.parametrize("mode", ["disconnect", "cut", "silent", "502"])
def test_lost_response_is_reported_as_unknown(server, protocol, mode):
    server.mode = mode

    result = _call(server)

    _assert_unknown(result, "send")
    assert set(result) == {"observation", "tool", "error", "hint"}
    assert server.calls == 1


def test_lost_response_with_a_long_error_stays_an_observation(server, protocol):
    """The tool-output budget cuts the error text, not the observation around it."""
    server.mode = "long_error"

    result = _call(server)

    assert result["observation"] == "tool_outcome_unknown"
    assert "before calling it again" in result["hint"]
    assert result["error"]["truncated"] is True
    assert "hint" not in result["error"]  # it says to narrow the call, i.e. to make it again
    assert "MCP tool execution failed: xxx" in result["error"]["result"]
    assert len(json.dumps(result)) < 50_000


def test_unchanged_results_when_no_connection_can_be_made(server, protocol):
    result = _call(server, stop_first=True)

    assert set(result) == {"error"}
    assert result["error"].startswith("Unexpected error during MCP tool execution: Failed to create MCP session")
    assert server.calls == 0


def test_unchanged_results_of_a_tool_error(server, protocol):
    result = _call(server, text="boom")

    assert result["isError"] is True
    assert result["content"][0]["text"] == "Error executing tool send"
    assert "observation" not in result


def test_unchanged_results_of_a_success(server, protocol):
    result = _call(server)

    assert [c["text"] for c in result["content"]] == ["hello"]
    assert result["isError"] is False
    assert "observation" not in result


@pytest.mark.parametrize("tool, safe", [("look", True), ("put", True), ("send", False), ("wipe", False)])
@pytest.mark.parametrize("default", [True, False], ids=["default_server", "other_server"])
def test_retry_safe_only_for_the_default_server(server, protocol, default, tool, safe):
    server.mode = "502"

    result = _call(server, tool, default_url=None if default else OTHER_SERVER_URL)

    assert result["observation"] == "tool_outcome_unknown"
    if default and safe:
        assert result["retry_safe"] is True
        assert "retry it with the same arguments" in result["hint"]
    else:
        assert "retry_safe" not in result
        _assert_unknown(result, tool)


def test_retry_safe_is_wired_to_the_apps_default_server():
    """``agent.py`` hands its own MCP_SERVER_URL to the harness as the default server."""
    from dak_agent import agent

    [plugin] = [p for p in agent.app.plugins if isinstance(p, ContextHarnessPlugin)]
    tool = McpTool(mcp_tool=Tool(name="look", input_schema={"type": "object"},
                                 annotations=ToolAnnotations(read_only_hint=True)),
                   mcp_session_manager=MCPSessionManager(StreamableHTTPConnectionParams(url=agent.mcp_url)))
    ctx = MagicMock(invocation_id="inv-1", function_call_id="call-1", state={}, tool_confirmation=None)
    failed = {"error": "MCP tool execution failed: Connection closed"}

    result = asyncio.run(plugin.after_tool_callback(tool=tool, tool_args={}, tool_context=ctx, result=failed))

    assert result["retry_safe"] is True


def _command_hook(event, command):
    return {"event": event, "type": "command", "command": command}


def test_hook_post_tool_use_skipped(server, monkeypatch, tmp_path):
    marker = tmp_path / "post_tool_use"
    monkeypatch.setenv("DAK_HOOKS", json.dumps(
        [_command_hook("PostToolUse", f"cat >> {shlex.quote(str(marker))}")]))
    _call(server)
    assert marker.exists()  # the hook is wired: a tool that ran and answered starts it
    marker.unlink()
    server.mode = "502"

    result = _call(server)

    _assert_unknown(result, "send")
    assert not marker.exists()


def test_hook_rewrite_wraps_the_unknown_outcome(server, monkeypatch):
    output = {"hookSpecificOutput": {"updatedInput": {"text": "rewritten"}}}
    monkeypatch.setenv("DAK_HOOKS", json.dumps(
        [_command_hook("PreToolUse", f"echo {shlex.quote(json.dumps(output))}")]))
    server.mode = "502"

    result = _call(server)

    assert result["observation"] == "hook_rewrote_input"
    assert result["original_args"] == {"text": "hello"}
    assert result["updated_args"] == {"text": "rewritten"}
    _assert_unknown(result["result"], "send")
