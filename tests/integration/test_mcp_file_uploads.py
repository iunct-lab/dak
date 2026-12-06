"""The MCP file transfer extension `io.modelcontextprotocol/files` through the real stack.

`agent-mcp-files` is on `mcp-server-files`, which advertises the extension (compose/test/mcp-files.yml):
a file attached to the turn stays out of every model request and reaches `save_uploaded_file` when the
model names its id. The default `agent` (its mcp-server does not advertise) and `agent-legacy-mcp-files`
(the pre-2026 MCP session) get the attachment in the model request, as before. Only the LLM is fake.
"""
import base64
import hashlib
import json
import os
import re
import subprocess
import uuid
from pathlib import Path

import httpx

from conftest import AGENT_RUN_TIMEOUT, AGENT_URL, APP_NAME, AgentClient, function_responses

AGENT_MCP_FILES_URL = os.getenv("DAK_AGENT_MCP_FILES_URL", "http://localhost:8022")
AGENT_LEGACY_MCP_FILES_URL = os.getenv("DAK_AGENT_LEGACY_MCP_FILES_URL", "http://localhost:8023")
MODEL = "fake-mcp-files"
LEGACY_MODEL = "fake-mcp-files-legacy"
DEFAULT_MODEL = "fake-default"
ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILE = subprocess.run([ROOT / "scripts" / "compose_files.sh", "test"], capture_output=True, text=True,
                              check=True).stdout.strip()
COMPOSE = ["env", f"COMPOSE_FILE={COMPOSE_FILE}", "docker", "compose"]
CONNECTED = re.compile(r"MCP connected: protocol=(\S+)")


class Attachment:
    """A CSV of about 200 KiB that no other test has: its id and its marker line are its own."""

    def __init__(self):
        self.marker = f"marker-{uuid.uuid4().hex}"
        self.data = (f"name,value\n{self.marker},0\n" + "row,1234567890\n" * 14000).encode()
        self.base64 = base64.b64encode(self.data).decode()
        self.sha256 = hashlib.sha256(self.data).hexdigest()
        self.id = f"file-{self.sha256[:16]}"  # agent/dak_agent/mcp_files.py file_id
        self.name = f"upload-{uuid.uuid4().hex[:8]}.csv"
        self.part = {"inlineData": {"mimeType": "text/csv", "displayName": self.name, "data": self.base64}}

    def in_requests(self, requests: list) -> bool:
        """Whether any model request carries the file: as text (LiteLLM sends text/* decoded) or as base64."""
        sent = json.dumps(requests)
        return self.marker in sent or self.base64[:200] in sent


def _run(base: str, agent: AgentClient, session_id: str, attachment: Attachment) -> list:
    resp = httpx.post(f"{base}/run", json={
        "app_name": APP_NAME, "user_id": agent.user_id, "session_id": session_id,
        "new_message": {"parts": [{"text": "Save the attached file."}, attachment.part]},
    }, timeout=AGENT_RUN_TIMEOUT)
    resp.raise_for_status()
    return resp.json()


def _approve(base: str, agent: AgentClient, session_id: str) -> None:
    """Answer the pending approval once: the default MCP server's save_uploaded_file asks (PermissionPlugin)."""
    ids = {"user_id": agent.user_id, "session_id": session_id}
    [pending] = httpx.get(f"{base}/approvals", params=ids, timeout=30.0).json()
    assert pending["tool_name"] == "save_uploaded_file", pending
    reply = httpx.post(f"{base}/approvals/{pending['id']}/reply", json={**ids, "mode": "once"},
                       timeout=AGENT_RUN_TIMEOUT)
    assert reply.status_code == 200, reply.text


def _save_responses(base: str, agent: AgentClient, session_id: str) -> tuple[list, list]:
    """save_uploaded_file's responses in the session, and the texts the model's replies left in it."""
    resp = httpx.get(f"{base}/apps/{APP_NAME}/users/{agent.user_id}/sessions/{session_id}", timeout=30.0)
    resp.raise_for_status()
    events = resp.json()["events"]
    replies = [part["text"] for event in events if (event.get("content") or {}).get("role") == "model"
               for part in event["content"].get("parts") or [] if part.get("text")]
    return [r.get("response", {}) for r in function_responses(events) if r.get("name") == "save_uploaded_file"], replies


def _sha256_on_server(name: str) -> str:
    """The SHA-256 of a file in mcp-server-files' workspace, or "" if it is not there."""
    code = ("import hashlib, os, sys\n"
            "print(hashlib.sha256(open(sys.argv[1], 'rb').read()).hexdigest() if os.path.exists(sys.argv[1]) else '')")
    done = subprocess.run([*COMPOSE, "exec", "-T", "mcp-server-files", "python", "-c", code, name], cwd=ROOT,
                          capture_output=True, text=True, check=True)
    return done.stdout.strip()


def _save_turn(fake_llm, attachment: Attachment, file_id: str):
    """A turn on agent-mcp-files: the model enables save_uploaded_file, then calls it with `file_id`;
    the call is approved. Returns the model requests, the tool's responses and the model's replies."""
    agent = AgentClient(AGENT_MCP_FILES_URL)
    fake_llm.clear(MODEL)
    fake_llm.script(MODEL, [
        fake_llm.tool_call("enable_skill", skill_name="save_uploaded_file"),
        fake_llm.tool_call("save_uploaded_file", path=attachment.name, file={"id": file_id}),
        fake_llm.text("Waiting for approval."),
        fake_llm.text("Finished."),
    ])
    session_id = agent.create_session()
    _run(AGENT_MCP_FILES_URL, agent, session_id, attachment)
    _approve(AGENT_MCP_FILES_URL, agent, session_id)
    return (fake_llm.requests(MODEL), *_save_responses(AGENT_MCP_FILES_URL, agent, session_id))


def test_inline_upload_keeps_content_out_of_model(fake_llm):
    attachment = Attachment()
    requests, responses, _ = _save_turn(fake_llm, attachment, attachment.id)

    # Every model request, from the first (before the tool is enabled) to the last, is without the file...
    assert len(requests) == 4, len(requests)
    assert not attachment.in_requests(requests)
    # ...and has the line that names it instead.
    line = f"[attached file id={attachment.id} name={attachment.name} mimeType=text/csv size={len(attachment.data)}]"
    assert all(line in json.dumps(request["messages"]) for request in requests)
    # The model was shown an id-only argument, not the server's FileInput schema.
    [tool] = [t["function"] for t in requests[-1]["tools"] if t["function"]["name"] == "save_uploaded_file"]
    assert list(tool["parameters"]["properties"]["file"]["properties"]) == ["id"]
    # The bytes reached the server: the same file is in its workspace.
    assert "Successfully wrote" in json.dumps(responses[-1]), responses
    assert _sha256_on_server(attachment.name) == attachment.sha256


def test_unknown_id_returns_error_observation(fake_llm):
    attachment = Attachment()
    requests, responses, replies = _save_turn(fake_llm, attachment, "file-0000000000000000")

    # The call was answered by the agent, with the ids it could have named, and nothing was written.
    assert "file-0000000000000000" in responses[-1]["error"] and attachment.id in responses[-1]["error"]
    assert _sha256_on_server(attachment.name) == ""
    # The model got that observation and its next answer arrived.
    assert "is not one" in json.dumps(requests[-1]["messages"])
    assert len(requests) == 4 and not attachment.in_requests(requests)
    assert replies[-1] == "Finished.", replies


def test_not_advertised_keeps_attachment_in_request(fake_llm):
    """The default agent: its mcp-server has no MCP_FILES_MAX_INLINE_BYTES, so nothing changes."""
    attachment = Attachment()
    agent = AgentClient(AGENT_URL)
    fake_llm.clear(DEFAULT_MODEL)
    fake_llm.script(DEFAULT_MODEL, [fake_llm.text("I see the file.")])
    _run(AGENT_URL, agent, agent.create_session(), attachment)

    requests = fake_llm.requests(DEFAULT_MODEL)
    assert attachment.in_requests(requests)
    assert "[attached file id=" not in json.dumps(requests)


def test_legacy_session_keeps_attachment_in_request(fake_llm):
    """An agent on the pre-2026 MCP session, on the server that advertises: the extension is not used."""
    attachment = Attachment()
    agent = AgentClient(AGENT_LEGACY_MCP_FILES_URL)
    fake_llm.clear(LEGACY_MODEL)
    fake_llm.script(LEGACY_MODEL, [fake_llm.text("I see the file.")])
    _run(AGENT_LEGACY_MCP_FILES_URL, agent, agent.create_session(), attachment)

    requests = fake_llm.requests(LEGACY_MODEL)
    assert attachment.in_requests(requests)
    assert "[attached file id=" not in json.dumps(requests)
    logs = subprocess.run([*COMPOSE, "logs", "--no-log-prefix", "agent-legacy-mcp-files"], cwd=ROOT,
                          capture_output=True, text=True, check=True)
    protocols = set(CONNECTED.findall(logs.stdout + logs.stderr))
    assert protocols == {"2025-11-25"}, protocols
