"""An Anthropic model's tool loop on a message thread (DAK_ANTHROPIC_MESSAGE_THREADS,
docs/design/anthropic-message-threads.md), seen in what the fake LLM receives.

`agent-message-threads` (compose/test/message-threads.yml) has the setting on; the
default `agent` does not. Both run `anthropic/fake-claude`, chosen with `dak:model`.
The fake LLM logs each /v1/messages request as received (a continue carries only the
new messages, no system, no tools) with its `thread` and beta header, and answers a
continue whose thread is gone with 404. Its response ids are random, so a chain is
checked by the order of the requests and by the ids a continue names.
"""
import json
import os
import threading
import time

import httpx
import pytest

from conftest import AGENT_RUN_TIMEOUT, APP_NAME, FAKE_LLM_URL, AgentClient, event_texts

MODEL = "fake-claude"
META_MODEL = "fake-threads-meta"  # the startup model of agent-message-threads: mode switch meta call, summaries
STATE = {"dak:model": f"anthropic/{MODEL}"}
BETA = "message-threads-2026-08-12"
AGENT_MESSAGE_THREADS_URL = os.getenv("DAK_AGENT_MESSAGE_THREADS_URL", "http://localhost:8020")
# This stack's mcp-server as the caller's own server: a URL that is not the agent's default
# one (the query), under DAK_ALLOWED_MCP_URLS, so its run_command needs no confirmation.
CALLER_MCP = "http://mcp-server:8000/mcp?via=caller"
SWITCH_META = json.dumps({"instruction": "Focus on reading files.",
                          "selected_tools": ["get_context_remaining", "switch_mode"], "selected_skills": []})


@pytest.fixture
def agent_message_threads():
    return AgentClient(AGENT_MESSAGE_THREADS_URL)


def _tool_loop(fake_llm, calls: int, final: str) -> None:
    """The model calls `get_context_remaining` `calls` times, then answers `final`."""
    fake_llm.clear(MODEL)
    fake_llm.script(MODEL, [fake_llm.tool_call("get_context_remaining")] * calls + [fake_llm.text(final)])


def _threaded(fake_llm) -> list:
    """The agent's requests on a thread (a mode switch's meta call and a compaction summary have none)."""
    return [r for r in fake_llm.requests(MODEL) if r["thread"] is not None]


def _size(entry: dict) -> int:
    """What the request put on the wire: system, tools and messages."""
    return len(json.dumps({"system": entry["system"], "tools": entry["tools"], "messages": entry["messages"]}))


def _assert_full(entry: dict) -> None:
    assert entry["thread"] == {"type": "create"}, entry["thread"]
    assert entry["system"], "a create carries the system instruction"
    assert entry["tools"], "a create carries the tool definitions"


def _assert_delta(entry: dict) -> None:
    assert entry["thread"]["type"] == "continue", entry["thread"]
    assert entry["system"] is None, "a continue sends no system"
    assert entry["tools"] == [], "a continue sends no tools"


def _session_events(agent: AgentClient, session_id: str) -> list:
    resp = httpx.get(f"{agent.base_url}/apps/{APP_NAME}/users/{agent.user_id}/sessions/{session_id}", timeout=30.0)
    resp.raise_for_status()
    return resp.json()["events"]


def test_message_threads_off(agent, fake_llm):
    """Without the setting the same loop sends the whole request each time, with no thread and no beta."""
    _tool_loop(fake_llm, 3, "off done")

    events = agent.run(agent.create_session(STATE), "Check the context three times.")

    requests = [r for r in fake_llm.requests(MODEL) if r["tools"]]
    assert len(requests) == 4, [r["thread"] for r in fake_llm.requests(MODEL)]
    for entry in requests:
        assert entry["thread"] is None and entry["beta"] is None, entry
        assert entry["system"], "every request carries the system instruction"
    assert [len(r["messages"]) for r in requests] == [1, 3, 5, 7]
    assert "off done" in event_texts(events), f"events: {events}"


def test_message_threads_continue(agent_message_threads, fake_llm):
    """The first request creates the thread; the next ones continue it with only the new messages."""
    _tool_loop(fake_llm, 3, "continue done")

    events = agent_message_threads.run(agent_message_threads.create_session(STATE), "Check the context three times.")

    requests = _threaded(fake_llm)
    # A 404 would show as a fifth request (a create sent again), so four also says every continue was accepted.
    assert [r["thread"]["type"] for r in requests] == ["create", "continue", "continue", "continue"], \
        [r["thread"] for r in requests]
    assert all(r["beta"] == BETA for r in requests), [r["beta"] for r in requests]
    create, *continues = requests
    _assert_full(create)
    for entry in continues:
        _assert_delta(entry)
        assert len(entry["messages"]) == 1, entry["messages"]  # only the tool result since the last reply
    ids = [r["thread"]["previous_message_id"] for r in continues]
    assert all(i.startswith("msg_") for i in ids) and len(set(ids)) == 3, ids  # a new reply each time
    # The whole conversation would be 3, 5 and 7 messages, and carry system and tools again.
    assert all(_size(r) < _size(create) for r in continues), [_size(r) for r in requests]
    assert "continue done" in event_texts(events), f"events: {events}"


def test_message_threads_recreate_after_mode_switch(agent_message_threads, fake_llm):
    """A mode switch changes the system instruction and the tools, so the thread cannot carry on:
    the next request is a create with the whole request; the one after it continues."""
    fake_llm.clear(META_MODEL)
    fake_llm.script(META_MODEL, [fake_llm.text(SWITCH_META)])
    fake_llm.clear(MODEL)
    fake_llm.script(MODEL, [fake_llm.tool_call("switch_mode", reason="focus", new_focus="read files"),
                            fake_llm.tool_call("get_context_remaining"), fake_llm.text("switched done")])

    events = agent_message_threads.run(agent_message_threads.create_session(STATE), "Look at the files.")

    requests = _threaded(fake_llm)
    assert [r["thread"]["type"] for r in requests] == ["create", "create", "continue"], [r["thread"] for r in requests]
    before, after, then = requests
    _assert_full(after)
    assert "Focus on reading files." in json.dumps(after["system"]), after["system"]
    assert after["system"] != before["system"]
    assert len(after["messages"]) == 3, after["messages"]  # the whole conversation so far
    _assert_delta(then)
    assert "switched done" in event_texts(events), f"events: {events}"


def test_message_threads_recreate_after_compaction(agent_message_threads, fake_llm):
    """After the session is compacted, the next invocation starts a new thread with the whole request,
    and its tool loop continues on it."""
    fake_llm.clear(MODEL)
    session_id = agent_message_threads.create_session(STATE)
    for i in range(8):  # DAK_COMPACTION_INTERVAL=3
        fake_llm.script(MODEL, [fake_llm.text(f"ack {i}")])
        agent_message_threads.run(session_id, f"turn {i} ({time.time_ns()})")
        if any((e.get("actions") or {}).get("compaction") for e in _session_events(agent_message_threads, session_id)):
            break
    else:
        pytest.fail("no compaction happened")
    sent = len(_threaded(fake_llm))
    fake_llm.script(MODEL, [fake_llm.tool_call("get_context_remaining"), fake_llm.text("after compaction")])

    events = agent_message_threads.run(session_id, f"one more ({time.time_ns()})")

    requests = _threaded(fake_llm)[sent:]
    assert [r["thread"]["type"] for r in requests] == ["create", "continue"], [r["thread"] for r in requests]
    _assert_full(requests[0])
    _assert_delta(requests[1])
    assert "after compaction" in event_texts(events), f"events: {events}"


def test_message_threads_expired(agent_message_threads, fake_llm):
    """A thread that expired between two requests of one turn answers the continue with 404;
    the agent sends the whole request again as a new thread, and the reply arrives."""
    fake_llm.clear(MODEL)
    # `sleep` keeps the turn between its first reply and its next request long enough to expire the thread.
    fake_llm.script(MODEL, [fake_llm.tool_call("run_command", command="sleep 4"), fake_llm.text("recovered")])
    state = {**STATE, "dak:tools": {"mcp_servers": [{"url": CALLER_MCP, "type": "http"}]}}
    session_id = agent_message_threads.create_session(state)
    result = {}

    def run():
        try:
            result["events"] = agent_message_threads.run(session_id, "Run the command.")
        except Exception as e:  # surfaced below, in the test's thread
            result["error"] = e

    runner = threading.Thread(target=run)
    runner.start()
    deadline = time.time() + 60
    while not _threaded(fake_llm) and time.time() < deadline:
        time.sleep(0.1)
    assert _threaded(fake_llm), "the agent never sent its first request"
    httpx.post(f"{FAKE_LLM_URL}/threads/expire", timeout=10.0).raise_for_status()
    runner.join(AGENT_RUN_TIMEOUT)

    assert not runner.is_alive() and "error" not in result, result
    requests = _threaded(fake_llm)
    # The continue (answered 404) is in the log as it was received; the create after it is the retry.
    assert [r["thread"]["type"] for r in requests] == ["create", "continue", "create"], [r["thread"] for r in requests]
    _, rejected, retry = requests
    _assert_delta(rejected)
    _assert_full(retry)
    assert len(retry["messages"]) == 3, retry["messages"]  # user, the tool call, its result
    assert _size(retry) > _size(rejected)
    assert "recovered" in event_texts(result["events"]), f"events: {result['events']}"
