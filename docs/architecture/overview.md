# Architecture Overview

The Decentralized Agent Kit (DAK) is designed to be a modular and extensible platform for building autonomous agents. It follows the Google Agent Development Kit (ADK) principles.

## Core Components

### 1. Agent Service (`agent/`)
The backend service responsible for:
- **LLM Integration**: Communicating with Large Language Models (Gemini, etc.) via `google-adk`.
- **State Management**: Storing conversation history and user context (PostgreSQL or In-Memory).
- **A2A Protocol**: Serving A2A 1.0 (and 0.3 for older peers) over JSON-RPC at `POST /a2a/dak_agent`, with the Agent Card at `GET /a2a/dak_agent/.well-known/agent-card.json` (see [a2a.md](a2a.md)).
- **MCP Server**: Exposing tools and resources via the Model Context Protocol.

### 2. BFF UI Service (`bff/`)
A lightweight FastAPI + HTMX web interface for interacting with the agent
(Backend For Frontend pattern), served at http://localhost:8002.
- **Chat Interface**: Streaming chat with the agent, including a "thinking process" view of tool calls.

### 3. CLI Tool (`cli/`)
A command-line interface for developers and power users.
- **Direct Access**: Interact with the Agent API from the terminal.
- **Automation**: Scriptable commands for agent tasks.

```mermaid
graph LR
    User[User] -->|Interacts| UI["Web UI (BFF: FastAPI + HTMX)"]
    User -->|Commands| CLI[CLI Tool]
    
    UI -->|API Requests| Agent["DAK Agent (Python)"]
    CLI -->|API Requests| Agent
    
    subgraph Backend Services
        Agent -->|Tools & Resources| MCP[MCP Server]
        Agent -->|Persists State| DB[(PostgreSQL)]
    end
    
    MCP -->|Executes| Tools["Tools (deep_think, etc.)"]
```
## Request log

The agent writes one `request` line per HTTP request to stderr, after a timestamp (`agent/dak_agent/request_log.py`). Where it goes after that (a log driver, CloudWatch) is the deployment's concern.

```
2026-01-01 00:00:00,000 request client=192.0.2.1 method=POST path="/run" status=200 ms=1234 app_name="dak_agent" user_id="demo-user" session_id="demo-session" approval_id=- mode=- trace_id=00000000000000000000000000000000
```

| field | source |
|-------|--------|
| `client` | the connection's peer address (`in-process` for the agent's own call from `/approvals/{id}/reply`; `X-Forwarded-For` is not read) |
| `method`, `path`, `status`, `ms` | the request and its response (for `/run_sse`, `ms` and `status` are those of the response start) |
| `app_name`, `user_id`, `session_id` | the path (`/apps/.../users/.../sessions/...`), else the body of `/run`, `/run_sse` and `/approvals/{id}/reply` (the ids the route acts on), else the query |
| `approval_id`, `mode` | `/approvals/{id}/reply` only: the path's id and the body's `mode` (`once` / `always` / `reject`) |
| `trace_id` | the trace of the request (32 hex digits): the caller's, or one DAK starts (below) |

Never logged: the prompt or any body, session state / `state_delta`, tool arguments, a question's answer, a `reason`. Values the caller chooses (`path`, `app_name`, `user_id`, `session_id`, `approval_id`) are written as JSON strings, so a newline or quote cannot forge a line or a field.

### Following a request from the caller

Over the HTTP API and A2A (`log_request` in `agent/dak_agent/server.py`, `agent/dak_agent/trace_context.py`; tests in `agent/tests/test_trace_context.py`):

- **Received:** the `traceparent` header (with `tracestate`), W3C Trace Context. The `dak.request` span becomes a child of the caller's span, in the caller's trace (`test_run_and_a2a_join_the_callers_trace`).
- **Returned:** every response carries the `trace_id` of the `request` line in the `X-DAK-Trace-Id` header, including DAK's own 400s and the 500 of an unhandled exception (`test_trace_id_header`, `test_trace_id_header_on_a_500`). A caller without OpenTelemetry can search DAK's logs and trace storage with it.
- **No `traceparent`, or an invalid one:** the request is not refused, and DAK starts a new trace (`test_missing_or_broken_traceparent`).
- **Recording is DAK's decision:** the caller's sampled flag is ignored, and the rate is the one DAK and the operator configure (`OTEL_TRACES_SAMPLER`; `LANGFUSE_SAMPLE_RATE` where LangFuse creates the provider), so a caller can neither stop DAK from recording a request nor raise the rate (`test_unsampled_flag_is_recorded`, `test_caller_cannot_change_the_rate`). The sampler is asked under an ID DAK generates, so the choice of trace ID does not matter either, and the spans inside the request follow the request's decision.
- **No baggage:** only `traceparent` and `tracestate` are read. LangFuse's SDK copies `langfuse_*` baggage entries to span attributes (`langfuse/_client/propagation.py`), which would let a caller write DAK's spans (`test_baggage_is_not_taken`).
- **Not protected:** someone who knows the `trace_id` of another request (the caller who received it, or a party DAK sent a `traceparent` to) can send it, and their own request then shows up in a search for that ID.
- **LangFuse** by default exports only LLM-related spans (`is_default_export_span` in `langfuse/span_filter.py`), so it drops the `dak.request` span; the LLM and tool steps still carry the caller's trace ID (not verified against a LangFuse server).

The Lambda entry point takes the same `traceparent` as a key of the event and returns `trace_id` in the result (`docs/architecture/serverless.md`); the rules above on an invalid `traceparent`, recording and baggage hold there too (`agent/tests/test_lambda_handler.py`; the event has no `tracestate` or baggage).

### Matching with tool calls

The ADK run and its tool calls are children of the request's trace, so the `trace_id` of a `request` line is the `trace_id` of the agent's `tool_call name=... trace_id=...` lines (`agent/dak_agent/permission.py`) and of the mcp-server's `tool_call` lines (format in `mcp-server/README.md`). To follow one request (or, when the caller sent a `traceparent`, every request it made in that trace):

```bash
docker compose logs agent mcp-server | grep 'trace_id=<id>'
```

## Infrastructure

- **Docker Compose**: Orchestrates all services (Agent, UI, Database).
- **PostgreSQL**: Provides persistence for conversation history.
