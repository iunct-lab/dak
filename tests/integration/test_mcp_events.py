"""The MCP Events extension `io.modelcontextprotocol/events` (poll only) through the real stack.

`mcp-server-events` advertises the extension and `agent-mcp-events` has the `poll_events` tool
(compose/test/mcp-events.yml). The agent's first `poll_events` only starts watching; a second client
then writes a file into the server's workspace, and the agent's next `poll_events` (a later turn of the
same session) returns that file's path. Only the LLM is fake. The write is a plain httpx 2026-07-28
`tools/call write_file`, like tests/integration/test_mcp_modern_client.py.
"""
import os
import uuid

import httpx

from conftest import AgentClient, function_responses

AGENT_MCP_EVENTS_URL = os.getenv("DAK_AGENT_MCP_EVENTS_URL", "http://localhost:8024")
MCP_EVENTS_URL = os.getenv("DAK_MCP_EVENTS_URL", "http://localhost:8094/mcp")
MODEL = "fake-mcp-events"
MODERN = "2026-07-28"


def _write_file(path: str, content: str) -> None:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "Mcp-Protocol-Version": MODERN,
        "Mcp-Method": "tools/call",
        "Mcp-Name": "write_file",
    }
    meta = {
        "io.modelcontextprotocol/protocolVersion": MODERN,
        "io.modelcontextprotocol/clientInfo": {"name": "dak-integration", "version": "0"},
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "write_file", "arguments": {"path": path, "content": content}, "_meta": meta}}
    resp = httpx.post(MCP_EVENTS_URL, json=payload, headers=headers, timeout=30.0)
    assert resp.status_code == 200, resp.text[:300]
    assert resp.json()["result"]["isError"] is False, resp.text[:300]


def _poll_responses(events: list) -> list:
    return [r.get("response", {}) for r in function_responses(events) if r.get("name") == "poll_events"]


def test_poll_events_returns_a_file_written_by_another_client(fake_llm):
    agent = AgentClient(AGENT_MCP_EVENTS_URL)
    fake_llm.clear(MODEL)
    fake_llm.script(MODEL, [
        fake_llm.tool_call("poll_events"),
        fake_llm.text("Watching the workspace."),
        fake_llm.tool_call("poll_events"),
        fake_llm.text("Saw the change."),
    ])
    session_id = agent.create_session()
    path = f"events-{uuid.uuid4().hex[:8]}.txt"

    first = _poll_responses(agent.run(session_id, "Start watching the workspace for file changes"))
    assert len(first) == 1, first
    assert first[0]["started"] is True and first[0]["events"] == [], first

    _write_file(path, "written by another client")

    second = _poll_responses(agent.run(session_id, "What changed?"))
    assert len(second) == 1, second
    assert second[0]["started"] is False, second
    assert path in [e["path"] for e in second[0]["events"]], second
