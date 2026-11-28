"""The fake LLM records what the agent sent it (messages and tool definitions),
per model, so tests can inspect the requests and clear them between runs."""
import httpx

from conftest import FAKE_LLM_URL, event_texts, system_instruction, tool_names

MODEL = "fake-requests-log"
TOOLS = [{"type": "function", "function": {"name": "dummy_tool", "parameters": {}}}]


def _send(**extra):
    resp = httpx.post(f"{FAKE_LLM_URL}/v1/chat/completions", json={
        "model": f"openai/{MODEL}",
        "messages": [{"role": "user", "content": "hello"}],
        **extra,
    }, timeout=10.0)
    resp.raise_for_status()


def _recorded() -> list:
    return httpx.get(f"{FAKE_LLM_URL}/requests/{MODEL}", timeout=10.0).json()


def test_get_requests_returns_tools_and_messages(fake_llm):
    fake_llm.clear(MODEL)
    _send(tools=TOOLS)
    _send()

    with_tools, without_tools = _recorded()
    assert with_tools["messages"] == [{"role": "user", "content": "hello"}]
    assert with_tools["tools"][0]["function"]["name"] == "dummy_tool"
    assert without_tools["tools"] == []


def test_delete_script_clears_requests_log(fake_llm):
    _send(tools=TOOLS)
    assert _recorded()

    fake_llm.clear(MODEL)
    assert _recorded() == []


def test_system_instruction_and_tool_names_helpers():
    entry = {
        "messages": [
            {"role": "system", "content": "You are DAK."},
            {"role": "user", "content": "hello"},
            {"role": "system", "content": "not the first"},
        ],
        "tools": [{"type": "function", "function": {"name": n, "parameters": {}}} for n in ("b_tool", "a_tool")],
    }
    assert system_instruction(entry) == "You are DAK."
    assert tool_names(entry) == ["b_tool", "a_tool"]  # in the order sent, not sorted

    assert system_instruction({"messages": [{"role": "user", "content": "hello"}], "tools": []}) == ""
    assert tool_names({"messages": [], "tools": []}) == []


def test_fake_llm_requests_returns_the_log(fake_llm):
    fake_llm.clear(MODEL)
    _send(tools=TOOLS)
    assert fake_llm.requests(MODEL) == _recorded()
    assert tool_names(fake_llm.requests(MODEL)[-1]) == ["dummy_tool"]


# --- Anthropic /v1/messages and the thinking-resend rule (#765) ---

CLAUDE = "fake-thinking-rule"
SIGNED = {"role": "assistant", "content": [
    {"type": "thinking", "thinking": "hmm", "signature": "sig-1"},
    {"type": "text", "text": "hi"},
]}


def _messages(system: str, messages: list) -> httpx.Response:
    return httpx.post(f"{FAKE_LLM_URL}/v1/messages", json={
        "model": f"anthropic/{CLAUDE}", "max_tokens": 16, "system": system, "messages": messages,
    }, timeout=10.0)


def test_thinking_resend_after_change_is_400(fake_llm):
    fake_llm.clear(CLAUDE)
    first = [{"role": "user", "content": "hello"}]
    assert _messages("sys A", first).status_code == 200
    resp = _messages("sys B", first + [SIGNED, {"role": "user", "content": "more"}])
    assert resp.status_code == 400
    assert resp.json()["error"]["type"] == "invalid_request_error"


def test_thinking_resend_without_change_is_200(fake_llm):
    fake_llm.clear(CLAUDE)
    first = [{"role": "user", "content": "hello"}]
    assert _messages("sys A", first).status_code == 200
    assert _messages("sys A", first + [SIGNED, {"role": "user", "content": "more"}]).status_code == 200


def test_change_without_thinking_is_200(fake_llm):
    fake_llm.clear(CLAUDE)
    first = [{"role": "user", "content": "hello"}]
    assert _messages("sys A", first).status_code == 200
    plain = {"role": "assistant", "content": [{"type": "text", "text": "hi"}]}
    assert _messages("sys B", first + [plain, {"role": "user", "content": "more"}]).status_code == 200


def test_scripted_thinking_is_returned_signed(fake_llm):
    fake_llm.clear(CLAUDE)
    fake_llm.script(CLAUDE, [fake_llm.thinking("pondering", fake_llm.text("done"))])
    body = _messages("sys A", [{"role": "user", "content": "hello"}]).json()
    assert [b["type"] for b in body["content"]] == ["thinking", "text"]
    assert body["content"][0]["signature"].startswith("sig-")
    assert body["stop_reason"] == "end_turn"


BETA = "message-threads-2026-08-12"
TOOL = {"name": "get_time", "input_schema": {"type": "object", "properties": {}}}


def _thread_post(thread: dict, **body) -> httpx.Response:
    return httpx.post(f"{FAKE_LLM_URL}/v1/messages", json={
        "model": f"anthropic/{CLAUDE}", "max_tokens": 16, "thread": thread, **body,
    }, headers={"anthropic-beta": BETA}, timeout=10.0)


def _create(text: str = "hello") -> dict:
    resp = _thread_post({"type": "create"}, system="sys A", tools=[TOOL],
                        messages=[{"role": "user", "content": text}])
    assert resp.status_code == 200
    return resp.json()


def test_anthropic_thread_create_continue(fake_llm):
    fake_llm.clear(CLAUDE)
    fake_llm.script(CLAUDE, [fake_llm.text("one"), fake_llm.text("two"), fake_llm.text("three")])
    first = _create()
    second = _thread_post({"type": "continue", "previous_message_id": first["id"]},
                          messages=[{"role": "user", "content": "more"}])
    assert second.status_code == 200
    assert second.json()["content"] == [{"type": "text", "text": "two"}]
    # A continue can continue from a continue's response too.
    third = _thread_post({"type": "continue", "previous_message_id": second.json()["id"]},
                         messages=[{"role": "user", "content": "again"}])
    assert third.status_code == 200 and third.json()["content"][0]["text"] == "three"

    log = _recorded_claude()
    assert [r["thread"] for r in log] == [
        {"type": "create"},
        {"type": "continue", "previous_message_id": first["id"]},
        {"type": "continue", "previous_message_id": second.json()["id"]},
    ]
    assert [r["beta"] for r in log] == [BETA] * 3
    # Logged as received: only the new messages, no system / tools.
    assert [len(r["messages"]) for r in log] == [1, 1, 1]
    assert log[0]["system"] == "sys A" and log[0]["tools"] == [TOOL]
    assert log[1]["system"] is None and log[1]["tools"] == []
    assert log[2]["messages"] == [{"role": "user", "content": "again"}]


def test_anthropic_thread_continue_unknown_404(fake_llm):
    fake_llm.clear(CLAUDE)
    resp = _thread_post({"type": "continue", "previous_message_id": "msg_nope"},
                        messages=[{"role": "user", "content": "more"}])
    assert resp.status_code == 404
    assert resp.json()["type"] == "error"
    assert resp.json()["error"]["type"] == "not_found_error"
    # An id that is not a string is unknown too (not a 500).
    resp = _thread_post({"type": "continue", "previous_message_id": ["msg_nope"]},
                        messages=[{"role": "user", "content": "more"}])
    assert resp.status_code == 404
    # An expired thread is just as unknown.
    first = _create()
    assert httpx.post(f"{FAKE_LLM_URL}/threads/expire", timeout=10.0).status_code == 200
    resp = _thread_post({"type": "continue", "previous_message_id": first["id"]},
                        messages=[{"role": "user", "content": "more"}])
    assert resp.status_code == 404
    # Clearing the model's script drops its threads too.
    second = _create()
    fake_llm.clear(CLAUDE)
    resp = _thread_post({"type": "continue", "previous_message_id": second["id"]},
                        messages=[{"role": "user", "content": "more"}])
    assert resp.status_code == 404


def test_anthropic_thread_continue_with_system_400(fake_llm):
    fake_llm.clear(CLAUDE)
    first = _create()
    cont = {"type": "continue", "previous_message_id": first["id"]}
    msgs = [{"role": "user", "content": "more"}]
    for extra in ({"system": "sys B"}, {"tools": [TOOL]}):
        resp = _thread_post(cont, messages=msgs, **extra)
        assert resp.status_code == 400
        assert resp.json()["error"]["type"] == "invalid_request_error"


def _recorded_claude() -> list:
    return httpx.get(f"{FAKE_LLM_URL}/requests/{CLAUDE}", timeout=10.0).json()


def test_anthropic_route_reaches_messages_endpoint(agent, fake_llm):
    fake_llm.clear("fake-claude")
    fake_llm.script("fake-claude", [fake_llm.text("claude says hi")])
    events = agent.run(agent.create_session({"dak:model": "anthropic/fake-claude"}), "hello")
    assert "claude says hi" in event_texts(events)
    assert len(fake_llm.requests("fake-claude")) == 1
