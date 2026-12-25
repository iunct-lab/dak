"""The caller's `traceparent` over HTTP and A2A (docs/architecture/overview.md, "Following a request from the caller").

The requests go to the real app of `server.py`. A sampler is read from the environment when
the provider is made, once per process, so the sampler cases run in subprocesses.
"""
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest

os.environ.setdefault("SESSION_SERVICE_URI", "memory://")

from fastapi.testclient import TestClient  # noqa: E402
from opentelemetry import baggage, trace  # noqa: E402
from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: E402

with patch("dak_agent.agent_card.add_skills_in_place", return_value=0):
    from dak_agent import request_log, server  # noqa: E402

from test_otel_export import Sink  # noqa: E402

CALLER_TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"
CALLER_SPAN = "00f067aa0ba902b7"
HEADER = "X-DAK-Trace-Id"
RUN = {"app_name": "dak_agent", "user_id": "u1", "session_id": "no-such-session",
       "new_message": {"role": "user", "parts": [{"text": "hi"}]}}
REPLY = {"user_id": "u1", "session_id": "no-such-session", "mode": "once"}
GET_TASK = {"jsonrpc": "2.0", "id": "1", "method": "GetTask", "params": {"id": "no-such-task"}}
CALLS = [
    ("POST", "/run", {"json": RUN}),
    ("POST", "/run_sse", {"json": RUN}),
    ("POST", "/approvals/adk-1/reply", {"json": REPLY}),
    ("POST", "/a2a/dak_agent", {"json": GET_TASK, "headers": {"A2A-Version": "1.0"}}),
    ("POST", "/run", {"json": {**RUN, "state_delta": {"dak_x": 1}}}),
]


def _traceparent(trace_id=CALLER_TRACE, span_id=CALLER_SPAN, flags="01"):
    return f"00-{trace_id}-{span_id}-{flags}"


@pytest.fixture(scope="module")
def exporter():
    exporter = InMemorySpanExporter()
    trace.get_tracer_provider().add_span_processor(SimpleSpanProcessor(exporter))
    return exporter


@pytest.fixture
def app(exporter, caplog):
    """A client of the real app, the `request` lines of the outer requests, and the spans."""
    exporter.clear()
    request_log.logger.addHandler(caplog.handler)  # the logger does not propagate to caplog's root handler

    def lines():
        return [m for r in caplog.records if r.name == request_log.logger.name
                if "client=in-process" not in (m := r.getMessage())]

    try:
        with TestClient(server.app, raise_server_exceptions=False) as client:
            yield client, lines, exporter.get_finished_spans
    finally:
        request_log.logger.removeHandler(caplog.handler)


def _send(client, call, traceparent=None):
    method, path, kwargs = call
    headers = dict(kwargs.get("headers", {}))
    if traceparent is not None:
        headers["traceparent"] = traceparent
    return client.request(method, path, **{**kwargs, "headers": headers})


def _line_id(line):
    return re.search(r"trace_id=([0-9a-f]{32})", line).group(1)


def _requests(spans):
    return [s for s in spans() if s.name == "dak.request"]


@pytest.mark.parametrize("call", [CALLS[0], CALLS[3]], ids=["run", "a2a"])
def test_run_and_a2a_join_the_callers_trace(app, call):
    client, lines, spans = app
    response = _send(client, call, _traceparent())
    assert response.status_code == (404 if call[1] == "/run" else 200)
    if call[1] != "/run":
        assert response.json()["error"]["code"] == -32001  # TaskNotFound: the A2A handler answered
    [span] = _requests(spans)
    assert format(span.parent.span_id, "016x") == CALLER_SPAN and span.parent.is_remote
    assert format(span.context.trace_id, "032x") == CALLER_TRACE
    [line] = lines()
    assert _line_id(line) == CALLER_TRACE


def test_tracestate_comes_with_the_parent(app):
    client, _, spans = app
    client.post("/run", json=RUN, headers={"traceparent": _traceparent(), "tracestate": "vendor=abc"})
    [span] = _requests(spans)
    assert span.context.trace_state.get("vendor") == "abc"


@pytest.mark.parametrize("call", CALLS, ids=["run", "run_sse", "reply", "a2a", "refused"])
def test_trace_id_header(app, call):
    client, lines, _ = app
    response = _send(client, call, _traceparent())
    [line] = lines()
    assert response.headers[HEADER] == _line_id(line) == CALLER_TRACE


def test_trace_id_header_on_a_500(app):
    client, lines, _ = app

    async def broken(*_):
        raise RuntimeError("boom")

    with patch.object(server, "_session_events", broken):
        response = client.get("/approvals?user_id=u&session_id=s", headers={"traceparent": _traceparent()})
    assert (response.status_code, response.text) == (500, "Internal Server Error")
    [line] = lines()
    assert response.headers[HEADER] == _line_id(line) == CALLER_TRACE


@pytest.mark.parametrize("traceparent", [
    "zz", _traceparent(trace_id="0" * 32), _traceparent(span_id="0" * 16),
], ids=["garbage", "zero-trace-id", "zero-span-id"])
def test_missing_or_broken_traceparent(app, traceparent):
    client, lines, spans = app
    without = _send(client, CALLS[0])
    broken = _send(client, CALLS[0], traceparent)
    assert broken.status_code == without.status_code == 404
    ids = [response.headers[HEADER] for response in (without, broken)]
    assert ids == [_line_id(line) for line in lines()]
    assert len(set(ids)) == 2 and not {CALLER_TRACE, "0" * 32} & set(ids)
    assert all(span.parent is None for span in _requests(spans))


@pytest.mark.parametrize("traceparent", [None, _traceparent()], ids=["without", "with"])
def test_reply_keeps_one_trace(app, traceparent):
    client, lines, spans = app

    async def pending(*_):
        return [{"id": "adk-1", "kind": "question", "status": "pending"}]

    with patch.object(server, "_pending", pending):
        _send(client, ("POST", "/approvals/adk-1/reply", {"json": {**REPLY, "answer": "yes"}}), traceparent)
    inner, outer = _requests(spans)  # the in-process `/run` ends first
    assert inner.parent.span_id == outer.context.span_id
    assert inner.context.trace_id == outer.context.trace_id
    assert _line_id(lines()[0]) == format(outer.context.trace_id, "032x")


def test_unsampled_flag_is_recorded(app):
    client, _, spans = app
    _send(client, CALLS[0], _traceparent(flags="00"))
    [span] = _requests(spans)
    assert span.context.trace_flags.sampled and format(span.context.trace_id, "032x") == CALLER_TRACE


def test_baggage_is_not_taken(app):
    client, _, spans = app
    seen = []

    def has_file_uri(_):
        seen.append(dict(baggage.get_all()))
        return False

    async def session_events(*_):
        seen.append(dict(baggage.get_all()))
        return []

    headers = {"traceparent": _traceparent(), "baggage": "langfuse_user_id=evil,k=v"}
    with patch.object(server, "_has_file_uri", has_file_uri), patch.object(server, "_session_events", session_events):
        client.post("/run", json=RUN, headers=headers)
        client.get("/approvals?user_id=u&session_id=s", headers=headers)
        client.post("/a2a/dak_agent", json=GET_TASK, headers={**headers, "A2A-Version": "1.0"})
    assert seen == [{}, {}]
    assert len(_requests(spans)) >= 3
    assert not [v for s in spans() for v in s.attributes.values() if "evil" in str(v)]


APP_CODE = f"""
import os
from unittest.mock import patch
from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
with patch("dak_agent.agent_card.add_skills_in_place", return_value=0):
    from dak_agent import server

exporter = InMemorySpanExporter()
trace.get_tracer_provider().add_span_processor(SimpleSpanProcessor(exporter))

def recorded(client, trace_id, flags, times):
    exporter.clear()
    for _ in range(times):
        client.post("/run", json={RUN!r}, headers={{"traceparent": f"00-{{trace_id}}-{CALLER_SPAN}-{{flags}}"}})
    return sum(s.name == "dak.request" for s in exporter.get_finished_spans())

with TestClient(server.app) as client:
    if os.environ.get("OTEL_TRACES_SAMPLER_ARG") == "0":
        print("RECORDED", recorded(client, "4bf92f3577b34da60000000000000001", "01", 1))
    elif "OTEL_TRACES_SAMPLER_ARG" in os.environ:
        print("RECORDED", recorded(client, "4bf92f3577b34da6ffffffffffffffff", "01", 200))
    else:
        print("RECORDED", recorded(client, "{CALLER_TRACE}", "00", 1))
trace.get_tracer_provider().force_flush()
"""


def _subprocess(code, **env):
    base = {k: v for k, v in os.environ.items() if not k.startswith(("LANGFUSE_", "OTEL_"))}
    base.update({"SESSION_SERVICE_URI": "memory://", **env})
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, env=base,
                          timeout=120).stdout


def _count(out, label="RECORDED"):
    [line] = [line for line in out.splitlines() if line.startswith(label + " ")]
    return [int(n) for n in line.split()[1:]]


def test_unsampled_flag_reaches_the_otlp_endpoint():
    sink = Sink()
    try:
        _subprocess(APP_CODE, OTEL_EXPORTER_OTLP_ENDPOINT=sink.url, OTEL_EXPORTER_OTLP_PROTOCOL="http/protobuf")
        assert [s["name"] for s in sink.spans if s["trace_id"] == CALLER_TRACE].count("dak.request") == 1
    finally:
        sink.close()


def test_caller_cannot_change_the_rate():
    """A rate of 0 stays 0 whatever the caller sends; at 0.5 an ID the ratio sampler would
    always drop is still recorded some of the time, so the caller's ID decides nothing."""
    cases = [(sampler, arg) for sampler in ("parentbased_traceidratio", "traceidratio") for arg in ("0", "0.5")]
    with ThreadPoolExecutor(len(cases)) as pool:
        counts = list(pool.map(
            lambda c: _count(_subprocess(APP_CODE, OTEL_TRACES_SAMPLER=c[0], OTEL_TRACES_SAMPLER_ARG=c[1]))[0], cases))
    for (sampler, arg), count in zip(cases, counts):
        if arg == "0":
            assert count == 0, sampler
        else:
            assert 0 < count < 200, (sampler, count)


# Langfuse makes its own provider (sampling by LANGFUSE_SAMPLE_RATE) and takes a tracer
# from it before `ensure_tracer_provider()` runs: the order of the Lambda entry point.
LANGFUSE_CODE = f"""
from dak_agent.patches import setup_telemetry
setup_telemetry()
from langfuse import get_client
from opentelemetry import trace
from dak_agent import trace_context

early = get_client()._otel_tracer
roots = children = 0
for _ in range(200):
    context = trace_context.caller_context({{"traceparent": "00-4bf92f3577b34da6ffffffffffffffff-{CALLER_SPAN}-01"}})
    with trace.get_tracer("dak").start_as_current_span("dak.request", context=context) as root:
        with early.start_as_current_span("llm") as child:
            roots += root.is_recording()
            children += child.is_recording()
print("RECORDED", roots, children)
"""


def test_tracers_made_before_the_sampler_is_wrapped_follow_the_request():
    sink = Sink()
    try:
        out = _subprocess(LANGFUSE_CODE, LANGFUSE_PUBLIC_KEY="pk-lf-dummy", LANGFUSE_SECRET_KEY="sk-lf-dummy",
                          LANGFUSE_BASE_URL=sink.url, LANGFUSE_SAMPLE_RATE="0.5")
    finally:
        sink.close()
    roots, children = _count(out)
    assert 0 < roots < 200 and children == roots
