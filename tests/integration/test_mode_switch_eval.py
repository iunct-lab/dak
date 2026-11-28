"""Mode switching on vs off on a real model (PBI #92, Task #222).

The same four-turn script goes to the same `agent` service twice: once started with
DISABLE_MODE_SWITCHING=false and once with =true (docker-compose.local-llm.yml passes
the variable through; the two runs differ in nothing else). The test process takes the
same variable to name the side, so one run prints one row, `switching-on` or
`switching-off`. Per side it counts the turns that called the expected tools, sums
`usageMetadata.totalTokenCount` and times each turn. Assertions are loose (a small
model is non-deterministic): the side must answer. A turn whose request fails
(timeout, 5xx, connection) counts as failed and the rest of the turns still run, so the
table always prints.

Token counts come from the events' usageMetadata, which holds the agent's own model
calls only. The Meta-Agent's call (agent/dak_agent/meta_llm.py, a direct
litellm.completion) reports its usage to no event, so it is not in the switching-on
row; the table says so.

Enable with DAK_SMOKE_REAL_LLM=1 after starting the stack with the local-llm overlay
(scripts/smoke_local_llm.sh). A slow CPU model may need DAK_AGENT_RUN_TIMEOUT raised.
"""
import os
import time

import httpx
import pytest

from conftest import event_texts, function_calls

pytestmark = pytest.mark.skipif(
    os.getenv("DAK_SMOKE_REAL_LLM") != "1",
    reason="real-LLM smoke: start the local-llm stack and set DAK_SMOKE_REAL_LLM=1",
)

# (prompt, tools the turn is expected to call). A turn is correct when all were called.
SCRIPT = [
    ("Use the list_skills tool to show me your available skills. Do not answer from memory.",
     {"list_skills"}),
    ("Enable the 'filesystem' skill with enable_skill, then use the read_file tool "
     "to read the file 'README.md' and tell me its first heading.",
     {"enable_skill", "read_file"}),
    ("Now I want to work on something different: finding files across the repository. "
     "Call the switch_mode tool with reason='need search tools' and new_focus='searching files'.",
     {"switch_mode"}),
    ("Use the search_files tool with pattern='*.md' and path='.', then name two of the files it found.",
     {"search_files"}),
]


def _run_script(client) -> list[dict]:
    session_id = client.create_session()
    turns = []
    for prompt, expected in SCRIPT:
        start = time.monotonic()
        try:
            events = client.run(session_id, prompt)
            error = ""
        except httpx.HTTPError as e:  # timeout, 5xx (raise_for_status), connection
            events, error = [], type(e).__name__
        seconds = time.monotonic() - start
        calls = [c["name"] for c in function_calls(events)]
        turns.append({
            "seconds": seconds,
            "calls": calls,
            "correct": expected <= set(calls),
            "tokens": sum((e.get("usageMetadata") or {}).get("totalTokenCount", 0) for e in events),
            "answered": bool(calls or event_texts(events)),
            "error": error,
        })
    return turns


def _table(results: dict[str, list[dict]]) -> str:
    model = os.getenv("LOCAL_MODEL_NAME", "(unknown)")
    lines = [f"model: {model}; turns: {len(SCRIPT)}",
             "side           correct  tokens  total_s  per-turn seconds        tools called per turn"]
    for side, turns in results.items():
        secs = " ".join(f"{t['seconds']:6.1f}" for t in turns)
        called = " | ".join(",".join(t["calls"]) or "-" for t in turns)
        lines.append(f"{side:<14} {sum(t['correct'] for t in turns)}/{len(turns)}     "
                     f"{sum(t['tokens'] for t in turns):6d}  {sum(t['seconds'] for t in turns):7.1f}  "
                     f"{secs}  {called}")
    errors = {s: [t["error"] for t in ts if t["error"]] for s, ts in results.items()}
    lines.append(f"failed requests: {errors}")
    lines.append("tokens: the agent's model calls (usageMetadata). The Meta-Agent's call on switch_mode "
                 "reports no usage, so it is not measured (switching-on tokens exclude it).")
    return "\n".join(lines)


def test_mode_switch_tool_accuracy_tokens_and_time(agent):
    off = os.getenv("DISABLE_MODE_SWITCHING", "false").lower() == "true"
    side = "switching-off" if off else "switching-on"
    results = {side: _run_script(agent)}
    print("\n" + _table(results))

    assert any(t["answered"] for t in results[side]), f"{side} returned nothing: {results[side]}"
