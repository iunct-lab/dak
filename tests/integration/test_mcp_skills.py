"""Skills an MCP server distributes (`io.modelcontextprotocol/skills`) through the real stack.

`mcp-skills-server` distributes the skill `greeting` and the tool `greet`; `agent-mcp-skills` has
MCP_EXPERIMENTAL_SKILLS on (compose/test/mcp-skills.yml). The default mcp-server, which the agent
also connects to, does not advertise the extension. Only the LLM is fake.

The id holds a digest of the skill's files, so the script of the first turn lists the skills and the
test reads the id from that result. A call that waits for approval still goes back to the model once,
with "requires confirmation": each such call is followed by a text in the script.
"""
import json
import os
import re

import httpx
import pytest

from conftest import (
    AGENT_RUN_TIMEOUT,
    AgentClient,
    function_responses,
    system_instruction,
    tool_names,
)

AGENT_MCP_SKILLS_URL = os.getenv("DAK_AGENT_MCP_SKILLS_URL", "http://localhost:8025")
MODEL = "fake-mcp-skills"
MARKER = "BODY-MARKER-greeting"


def _pending(agent, session_id):
    resp = httpx.get(f"{agent.base_url}/approvals",
                     params={"user_id": agent.user_id, "session_id": session_id}, timeout=30.0)
    resp.raise_for_status()
    return resp.json()


def _reply(agent, session_id, approval_id, mode):
    resp = httpx.post(f"{agent.base_url}/approvals/{approval_id}/reply",
                      json={"user_id": agent.user_id, "session_id": session_id, "mode": mode},
                      timeout=AGENT_RUN_TIMEOUT)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _answers(events, name):
    return [r.get("response") for r in function_responses(events) if r.get("name") == name]


def _ask_to_enable(fake_llm, *after):
    """List the skills, then have the model call `enable_skill` with the listed id.
    Returns (agent, session_id, the pending approval); after the approval the model plays `after`."""
    agent = AgentClient(AGENT_MCP_SKILLS_URL)
    session_id = agent.create_session()
    fake_llm.clear(MODEL)
    fake_llm.script(MODEL, [fake_llm.tool_call("list_skills"), fake_llm.text("Listed.")])
    [listed] = _answers(agent.run(session_id, "Which skills are there?"), "list_skills")
    listed = json.dumps(listed)
    found = re.search(r"mcp:skills-server/greeting@[0-9a-f]{32}", listed)
    assert found, listed
    assert "How to greet someone with this server" in listed
    assert MARKER not in listed

    fake_llm.script(MODEL, [fake_llm.tool_call("enable_skill", skill_name=found.group(0)),
                            fake_llm.text("Waiting for your approval."), *after])
    agent.run(session_id, "Greet Ada the way the server says")
    [item] = _pending(agent, session_id)
    assert (item["kind"], item["tool_name"], item["status"]) == ("approval", "enable_skill", "pending"), item
    # Waiting for the user: the model has not seen the body or the server's tool
    assert MARKER not in json.dumps(fake_llm.requests(MODEL))
    assert all("greet" not in tool_names(r) for r in fake_llm.requests(MODEL))
    return agent, session_id, item


@pytest.fixture(autouse=True)
def _clear_script(fake_llm):
    yield
    fake_llm.clear(MODEL)


def test_approved_skill_gives_the_body_as_a_tool_result_and_the_servers_tool(fake_llm):
    agent, session_id, item = _ask_to_enable(
        fake_llm, {"tool_call": {"name": "greet", "args": {"name": "Ada"}}},
        fake_llm.text("Waiting for your approval."), fake_llm.text("Greeted."))

    [enabled] = _answers(_reply(agent, session_id, item["id"], "once"), "enable_skill")
    assert MARKER in json.dumps(enabled), enabled
    assert "distributed by MCP server 'skills-server'" in json.dumps(enabled), enabled

    after_enable = fake_llm.requests(MODEL)[-1]
    assert "greet" in tool_names(after_enable), tool_names(after_enable)
    assert any(MARKER in (m.get("content") or "") for m in after_enable["messages"] if m["role"] == "tool")

    # The server's tool asks on its own (a server other than the default one)
    [greet] = _pending(agent, session_id)
    assert greet["tool_name"] == "greet", greet
    [greeted] = _answers(_reply(agent, session_id, greet["id"], "once"), "greet")
    assert "Hello, Ada! (from skills-server)" in json.dumps(greeted), greeted

    requests = fake_llm.requests(MODEL)
    assert all(system_instruction(r) for r in requests)
    assert not [r for r in requests if MARKER in system_instruction(r)]


def test_rejected_skill_gives_no_body_and_no_tool(fake_llm):
    agent, session_id, item = _ask_to_enable(fake_llm, fake_llm.text("Understood."))

    [refused] = _answers(_reply(agent, session_id, item["id"], "reject"), "enable_skill")
    assert "denied_by_user" in json.dumps(refused), refused
    assert _pending(agent, session_id) == []
    requests = fake_llm.requests(MODEL)
    assert MARKER not in json.dumps(requests)
    assert all("greet" not in tool_names(r) for r in requests)
