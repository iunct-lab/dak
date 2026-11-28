"""The agent container exports GenAI-convention spans (invoke_agent, a model call,
execute_tool) to the OTLP endpoint set by OTEL_EXPORTER_OTLP_ENDPOINT (compose/test/otel.yml
points it at otlp-sink). No LangFuse key is set; message content is off by default.
This test checks the v2 shape (GenAI semconv 1.44: no call_llm span) of the default setup.
The opt-in case (message content on) is checked in agent/tests/test_otel_export.py."""
import json
import time

import httpx

from conftest import AGENT_RUN_TIMEOUT, AGENT_URL, APP_NAME, OTLP_SINK_URL

MODEL = "fake-default"
REPLY_MARKER = "otlp-reply-marker-7f3a"
PROMPT_MARKER = "otlp-prompt-marker-2c9e"
# run_command always returns "Exit code: N\nStdout:\n..." (mcp-server/main.py), whatever git prints
RESULT_MARKER = "Stdout:"


def _spans_of_run() -> list:
    deadline = time.time() + 20
    spans = []
    while time.time() < deadline:
        spans = httpx.get(f"{OTLP_SINK_URL}/spans", timeout=10.0).json()
        ops = {s["attributes"].get("gen_ai.operation.name") for s in spans}
        if "execute_tool" in ops and "invoke_agent" in ops and ops & {"chat", "generate_content"}:
            break
        time.sleep(0.5)
    return spans


def test_genai_spans(agent, fake_llm):
    httpx.delete(f"{OTLP_SINK_URL}/spans", timeout=10.0)
    fake_llm.clear(MODEL)
    fake_llm.script(MODEL, [fake_llm.tool_call("run_command", command="git status"), fake_llm.text(REPLY_MARKER)])
    payload = {
        "app_name": APP_NAME,
        "user_id": agent.user_id,
        "session_id": agent.create_session(),
        "new_message": {"parts": [{"text": f"run it {PROMPT_MARKER}"}]},
        "state_delta": {"dak:tools": ["run_command"]},
    }
    resp = httpx.post(f"{AGENT_URL}/run", json=payload, timeout=AGENT_RUN_TIMEOUT)
    resp.raise_for_status()
    # the markers did reach the model, so their absence from the spans below means something
    sent = json.dumps(fake_llm.requests(MODEL))
    assert PROMPT_MARKER in sent and RESULT_MARKER in sent

    spans = _spans_of_run()
    [tool] = [s for s in spans if s["attributes"].get("gen_ai.operation.name") == "execute_tool"
              and s["attributes"].get("gen_ai.tool.name") == "run_command"]
    # only this run's trace: spans of an earlier run may still arrive
    run = [s for s in spans if s["trace_id"] == tool["trace_id"]]
    ops = {s["attributes"].get("gen_ai.operation.name"): s for s in run}
    assert "invoke_agent" in ops, f"spans: {[s['name'] for s in spans]}"
    model_calls = [s for s in run if s["attributes"].get("gen_ai.operation.name") in ("chat", "generate_content")]
    assert model_calls, f"spans: {[s['name'] for s in spans]}"
    assert all(s["attributes"].get("gen_ai.request.model") for s in model_calls)
    # v2 has no call_llm span
    assert "call_llm" not in {s["name"] for s in run}, f"spans: {[s['name'] for s in run]}"
    # content is opt-in: the prompt, reply, tool arguments and tool result are in no attribute
    values = [str(v) for s in run for v in s["attributes"].values()]
    assert not [v for v in values if PROMPT_MARKER in v or REPLY_MARKER in v or RESULT_MARKER in v or "git status" in v]
