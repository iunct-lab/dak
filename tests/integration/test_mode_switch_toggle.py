"""DISABLE_MODE_SWITCHING (#221): after a `switch_mode` call the Meta-Agent
(mode_manager) makes one more model call, but only when switching is on.

The count is read from the fake LLM's request log. The Meta-Agent reads the same
scripted model as the agent (see test_cli.py), so with switching on the script
carries its JSON reply between the tool call and the final text.
"""
import json
import os

from conftest import AgentClient

ON_MODEL = "fake-default"  # the default `agent` (switching on)
OFF_MODEL = "fake-no-modeswitch"  # compose/test/mode-switch.yml (switching off)
OFF_URL = os.getenv("DAK_AGENT_NO_MODESWITCH_URL", "http://localhost:8021")

META_REPLY = json.dumps({"instruction": "Answer briefly.", "selected_tools": ["switch_mode"], "selected_skills": []})


def _run(fake_llm, client, model, responses):
    """Run one turn with `responses` scripted; return how many model calls the turn made."""
    fake_llm.clear(model)
    fake_llm.script(model, responses)
    session_id = client.create_session()
    events = client.run(session_id, "Switch your mode, then answer.")
    assert any("Switched." in text for text in _texts(events)), events
    return len(fake_llm.requests(model))


def _texts(events):
    return [p["text"] for e in events for p in (e.get("content") or {}).get("parts", []) if p.get("text")]


def _agent_turn():
    """The responses the agent itself consumes: a switch_mode call, then the answer."""
    return [
        {"tool_call": {"name": "switch_mode", "args": {"reason": "need other tools", "new_focus": "answer"}}},
        {"text": "Switched."},
    ]


def test_switch_mode_calls_the_meta_agent_when_switching_is_on(fake_llm, agent):
    first, answer = _agent_turn()
    calls = _run(fake_llm, agent, ON_MODEL, [first, {"text": META_REPLY}, answer])
    assert calls == len(_agent_turn()) + 1  # + the Meta-Agent


def test_switch_mode_makes_no_meta_agent_call_when_switching_is_off(fake_llm):
    off_agent = AgentClient(OFF_URL)
    calls = _run(fake_llm, off_agent, OFF_MODEL, _agent_turn())
    assert calls == len(_agent_turn())
