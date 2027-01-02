# DAK Agent

The main agent service for the Decentralized Agent Kit.

## Overview

The DAK Agent is a FastAPI-based service that provides an intelligent agent powered by Large Language Models (LLMs). It supports multiple LLM providers, integrates with the Model Context Protocol (MCP) for tool usage, and implements Agent-to-Agent (A2A) communication.

## Architecture

```
┌──────────────────────────────────────────────────────────┐
│                      DAK Agent                           │
│                    (google-adk)                          │
├──────────────────────────────────────────────────────────┤
│                                                          │
│  ┌────────────┐  ┌─────────────┐  ┌─────────────────┐    │
│  │ ADK Web    │  │ LLM Manager │  │  MCP Client     │    │
│  │            │  │             │  │                 │    │
│  │ • /run     │  │ • Gemini    │  │ • Tool Discovery│    │
│  │ • /apps/*  │  │ • OpenAI    │  │ • Tool Execute  │    │
│  │            │  │ • Anthropic │  │                 │    │
│  └────────────┘  └─────────────┘  └─────────────────┘    │
│         │               │                    │           │
│         └───────────────┴────────────────────┘           │
│                         │                                │
│              ┌──────────▼──────────┐                     │
│              │   Agent Core        │                     │
│              │  • State Manager    │                     │
│              │  • Chat History     │                     │
│              │  • A2A Handler      │                     │
│              └─────────────────────┘                     │
└──────────────────────────────────────────────────────────┘
```

## Features

### LLM Integration

Supports multiple LLM providers with automatic tool calling:

- **Gemini**: Google's Gemini models (`gemini-...`; the built-in default and its notes are in `env.example.d/10-llm.env`)
- **OpenAI**: `openai/<model>`
- **Anthropic**: `anthropic/<model>`

The provider is selected by the LiteLLM-format `MODEL_NAME`; configure via environment variables:
```bash
MODEL_NAME=<litellm-model>  # optional: 'gemini-...', 'openai/...', 'anthropic/...', 'bedrock/...', 'ollama_chat/...'
GOOGLE_API_KEY=your_key
OPENAI_API_KEY=your_key  # if using OpenAI
ANTHROPIC_API_KEY=your_key  # if using Anthropic
```

### MCP Client Integration

The agent dynamically discovers and executes tools from the MCP Server:

1. **Tool Discovery**: Lists available tools at runtime
2. **Schema Conversion**: Converts MCP tool schemas to LLM function schemas
3. **Tool Execution**: Executes tools via MCP protocol
4. **Result Integration**: Feeds tool results back to LLM

See [MCP Integration Guide](../docs/guides/mcp_integration.md) for details.

### State Management

Conversation history is persisted using:

- **PostgreSQL** (default): Uses PostgreSQL for persistence via `google-adk`
- **InMemory** (fallback): In-memory storage if database unavailable

State is keyed by `(user_id, session_id)` for multi-user support.
The cross-session memory served by mcp-server (`save_memory` / `load_memory`) is not split per user: every user of one mcp-server reads and writes the same files, so DAK's memory assumes single-user operation.
To serve several users, run one mcp-server (and its `/projects`) per user. See "セッションをまたぐ記憶" in `docs/architecture/harness_engineering.md`.

### Authentication

Supports three authentication modes:

1. **JWT**: Validates NextAuth.js tokens from UI
2. **Header-based**: Uses `X-User-ID` and `X-Session-ID` headers
3. **Debug**: Falls back to default user/session for development

### A2A Protocol

Agent-to-Agent communication endpoints (A2A 1.0 over JSON-RPC; 0.3 peers are still accepted):

- `GET /a2a/dak_agent/.well-known/agent-card.json`: Agent Card (written by `entrypoint.sh`; `AGENT_NAME` sets the card's `name`, `AGENT_PUBLIC_URL` the endpoint it advertises; `skills` lists the skills loaded from `AGENT_SKILLS_DIRS`)
- `POST /a2a/dak_agent`: JSON-RPC (`SendMessage`, `SendStreamingMessage`, `GetTask`, … and the 0.3 `message/send` / `message/stream`)

The path is the ADK app's directory (`dak_agent`), not `AGENT_NAME`. The gap to the A2A specification and the version policy: [docs/architecture/a2a.md](../docs/architecture/a2a.md).

Card signatures (off by default): with `AGENT_CARD_SIGNING_KEY_FILE` (an EC P-256 private key PEM file) set, the card is served with one ES256 signature (`kid` = `AGENT_CARD_SIGNING_KID`).
A consumer checks a peer's card with the public key PEM file in that peer's `a2a_peers[].card_public_key_file`, and puts the result (`verified` / `unsigned` / `invalid` / `unchecked`) first in the sub-agent's description; no result drops the peer.
A consumer also adds the peer card's description and skills to the sub-agent's description (cut at 1024 characters), so `a2a_peers[].capabilities` is optional.
Key commands and the four states: [docs/architecture/a2a.md](../docs/architecture/a2a.md) §7.

## API Endpoints

### Main endpoints

#### `POST /run`

Run the agent with a prompt.

**Request**:
```json
{
  "app_name": "dak_agent",
  "user_id": "user123",
  "session_id": "session_abc",
  "new_message": {
    "parts": [{"text": "Use deep_think to analyze consciousness"}]
  }
}
```

**Response**:
```json
[
  {
    "content": {
      "role": "model",
      "parts": [{"text": "Based on the DeepThink analysis..."}]
    }
  }
]
```

#### `GET /capabilities`

Get agent capabilities.

**Response**:
```json
{
  "name": "dak-agent",
  "capabilities": ["chat", "tool_use", "a2a"]
}
```

## Configuration

### Environment Variables

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `MODEL_NAME` | No | `DEFAULT_MODEL_NAME` in `dak_agent/config.py` | LiteLLM model name; its prefix selects the provider. Switching models is an env change, never a code change |
| `GOOGLE_API_KEY` | Yes* | - | Google Gemini API key |
| `OPENAI_API_KEY` | Yes* | - | OpenAI API key |
| `ANTHROPIC_API_KEY` | Yes* | - | Anthropic API key |
| `SESSION_SERVICE_URI` | No | `postgresql://...` | PostgreSQL connection string |
| `MCP_SERVER_URL` | No | `http://mcp-server:8000/mcp` | MCP Server URL |
| `MCP_EXPERIMENTAL_EVENTS` | No | - | `true` gives the agent a `poll_events` tool that sends one MCP `events/poll` (Events extension, experimental) to the default MCP server per call, to learn which workspace files changed. Nothing polls in the background. Unset = no tool |
| `MCP_EXPERIMENTAL_SKILLS` | No | - | `true` adds the skills that connected MCP servers distribute (Skills extension, Beta) to `list_skills`; `enable_skill` asks the user before reading one. The server's text is untrusted input. Unset = off. See `docs/agent_skills.md` |
| `NEXTAUTH_SECRET` | No | - | NextAuth.js secret for JWT validation |
| `LANGFUSE_PUBLIC_KEY` | No | - | Langfuse public key for monitoring |
| `LANGFUSE_SECRET_KEY` | No | - | Langfuse secret key for monitoring |
| `LANGFUSE_BASE_URL` | No | `https://cloud.langfuse.com` | Langfuse API endpoint |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | No | - | OTLP/HTTP endpoint the GenAI spans are sent to (any OTel backend). Unset = nothing is sent |
| `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT` | No | - | `SPAN_ONLY` puts the prompts and replies (`gen_ai.input.messages` / `gen_ai.output.messages`) and the tool call's arguments and result (`gen_ai.tool.call.arguments` / `gen_ai.tool.call.result`) on the spans. Unset = no content (without Langfuse keys; see "With Langfuse" below) |
| `AGENT_CARD_SIGNING_KEY_FILE` | No | - | Path of the PEM private key (EC P-256) the Agent Card is signed with. Unset = not signed |
| `AGENT_CARD_SIGNING_KID` | No | `AGENT_NAME` | `kid` of the card's signature |

*At least one LLM provider API key is required

### Tracing (OpenTelemetry)

LLM calls and tool executions are traced as spans of the OpenTelemetry GenAI conventions (`gen_ai.operation.name` = `invoke_agent` / `chat` or `generate_content` / `execute_tool`, `gen_ai.request.model`, `gen_ai.tool.name`). A tool call's span shares its trace ID with the MCP server's log line. With Langfuse keys set, the span names and the content on them differ: see "With Langfuse" below.

**Any OTLP backend** (Phoenix, an OTel Collector, Jaeger, ...): set the standard OTel variables; nothing DAK-specific.

```bash
OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318
OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
```

The same endpoint also receives the agent's metrics and logs (`/v1/metrics`, `/v1/logs`), as the standard OTel variables define. Without `OTEL_EXPORTER_OTLP_ENDPOINT` nothing is sent. An endpoint that cannot be reached does not fail a run.

**Message content is off by default** (without Langfuse keys; with them, see "With Langfuse" below). Prompts, replies, tool arguments and tool results are not put on the spans. `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=SPAN_ONLY` makes google-adk put the prompts and replies on the model-call spans (`gen_ai.input.messages` / `gen_ai.output.messages`) and the tool call's arguments and result on the `execute_tool` span (`gen_ai.tool.call.arguments` / `gen_ai.tool.call.result`). google-adk redacts credentials inside a tool result but sends everything else as it is, so opt in only for a backend you trust. Since google-adk 2.13 this is all done by google-adk itself; before, DAK added only the arguments.

**With Langfuse** ([langfuse.com](https://langfuse.com)): set the keys below and the spans also reach `<LANGFUSE_BASE_URL>/api/public/otel`, in addition to the OTLP endpoint if you set one. With the keys set, the spans take the OpenInference shape that Langfuse reads: a run is `invocation` → `agent_run` → one `call_llm` span per model call, with `execute_tool` spans for the tools. Each `call_llm` span carries that call's prompt and reply (`llm.input_messages.*` / `llm.output_messages.*`), `invocation` carries the run's input and output, `agent_run` its output, and `execute_tool` carries the tool's arguments and result. google-adk's own `invoke_agent` span is not sent; the `call_llm` and `execute_tool` spans keep their `gen_ai.*` attributes. Both destinations share one tracer provider, so with Langfuse keys set these spans — prompts and replies included, whatever the content setting above — reach the OTLP endpoint too. The OpenInference attributes are written as they are: the credential redaction google-adk applies to its own `gen_ai.tool.call.result` does not cover them, so set the keys only when you trust both destinations with that content.

1. Create a free account at [cloud.langfuse.com](https://cloud.langfuse.com)
2. Get your public and secret keys from project settings
3. Set environment variables:
   ```bash
   LANGFUSE_PUBLIC_KEY=pk-lf-...
   LANGFUSE_SECRET_KEY=sk-lf-...
   LANGFUSE_BASE_URL=https://cloud.langfuse.com  # EU region (default)
   # or https://us.cloud.langfuse.com for US region
   ```
4. Restart the agent - traces will appear in your Langfuse dashboard

**Note**: Both are completely optional. The agent works normally without them.

### Dependencies

Managed via `uv` and defined in `pyproject.toml`:

- `fastapi`: Web framework
- `uvicorn`: ASGI server
- `google-generativeai`: Gemini integration
- `mcp`: MCP protocol client
- `pymongo`: MongoDB/FerretDB client
- `pyjwt`: JWT validation

## Development

### Local Setup

```bash
cd agent
uv sync
export GOOGLE_API_KEY=your_key
export PYTHONPATH=$PYTHONPATH:$(pwd)/src
uv run uvicorn src.main:app --reload
```

### Running with Docker

```bash
docker compose up --build -d agent
docker compose logs agent -f
```

**Run the agent as a single process.** The lock that serialises replies to pending approvals and
questions (`_session_locks` in `dak_agent/server.py`) is an in-process `asyncio.Lock`, so run one
uvicorn worker, as the `CMD` in `agent/Dockerfile` does. With several workers or several containers,
two replies in the same session can both pass the pending check, and an approved tool can run twice.
The lock covers `POST /approvals/{id}/reply` only; an answer sent straight to `/run` is not checked.
The Lambda entry point (`dak_agent/lambda_handler.py`) does not use it: it takes a per-session lock
with a DynamoDB conditional write. See [the approval queue design](../docs/design/approval-queue.md).

### Testing

```bash
# Test agent endpoint
curl -X POST http://localhost:8000/api/run \
  -H "Content-Type: application/json" \
  -d '{"prompt": "Hello"}'

# Test with MCP tool
curl -X POST http://localhost:8000/api/run \
  -H "Content-Type: application/json" \
  -d '{"prompt": "Use deep_think to analyze AI"}'
```

## Project Structure

```
agent/
├── src/
│   ├── main.py              # FastAPI app entry point
│   ├── agent.py             # Core agent logic
│   ├── llm.py               # LLM provider implementations
│   ├── mcp_client.py        # MCP Client for tool usage
│   ├── state_manager.py     # Conversation history management
│   ├── auth.py              # JWT authentication
│   ├── a2a_handler.py       # Agent-to-Agent communication
│   └── api/
│       ├── ui.py            # UI-facing endpoints
│       └── a2a.py           # A2A protocol endpoints
├── pyproject.toml           # Project dependencies
├── Dockerfile               # Container image definition
└── README.md                # This file
```

## Logs

View agent logs:

```bash
docker compose logs agent -f
```

Expected log entries:

```
INFO:     Started server process [N]
INFO:state_manager:Initializing MongoStateManager
INFO:     Application startup complete
API: Received run request with prompt: ...
MCPClient: Connecting to http://mcp-server:8000/mcp...
MCP connected: protocol=2025-11-25 server=dak-agent-mcp/1.30.0 capabilities=experimental,prompts,resources,tools
MCPClient: Calling tool deep_think with args {...}
GeminiModel: Generating content for prompt: ...
```

`MCP connected` is logged once per MCP connection: the protocol version the agent
and the server agreed on, the server's name/version, and the capabilities the server
declared. The version is `2026-07-28` when the agent connects with
`ADK_ENABLE_MCP_MODERN_PROTOCOL=1` and the server speaks it. Headers, URLs and
credentials are not logged.

## See Also

- [MCP Integration Guide](../docs/guides/mcp_integration.md)
- [Docker Deployment Guide](../docs/getting-started/docker_deployment.md)
- [CLI Usage Guide](../docs/guides/cli_usage.md)
