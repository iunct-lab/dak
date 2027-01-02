# Testing Matrix & Environment Variables

This document outlines the key environment variables that control the agent's behavior and defines the critical test scenarios for verifying these configurations.

## Environment Variables

| Variable | Default | Description |
| :--- | :--- | :--- |
| `ENABLE_AP2_PROTOCOL` | `false` | Enables DAK's own payment flow (PaymentRequired handling, Wallet tools). Not compliant with Google AP2 or x402. |
| `ENABLE_A2A_CONSUMER` | `false` | Enables Agent-to-Agent (A2A) consumer capabilities. |
| `ENABLE_ENFORCER_MODE` | `false` | Enables "Enforcer Mode" where the agent is restricted to tool usage only (no direct text). |
| `SOLANA_USE_MOCK` | `true` | **CRITICAL**: If `true` (the default), uses a mock Solana wallet with 1000 SOL. Set to `false` explicitly to connect to a real network. |
| `SOLANA_NETWORK` | `devnet` | Target Solana network (`devnet`, `mainnet`, or RPC URL). |
| `AGENT_INSTRUCTION` | (Default Prompt) | The system instruction for the agent. Critical for defining behavior (e.g., "You are a Consumer Agent"). |
| `MCP_SERVER_URL` | `http://mcp-server:8000/mcp` | URL of the Model Context Protocol server. |
| `LANGFUSE_PUBLIC_KEY` | - | Langfuse Public Key for observability. |
| `LANGFUSE_SECRET_KEY` | - | Langfuse Secret Key for observability. |

> [!NOTE]
> The scenarios below are automated in `tests/integration/` (run via
> `COMPOSE_FILE=$(./scripts/compose_files.sh test) docker compose up -d --build --wait`
> followed by `cd tests/integration && uv run pytest`). The `integration` job of
> `.github/workflows/ci.yml` runs them on GitHub Actions, except the tests listed below.

### Tests skipped in CI

A green CI run does not include these tests: `ci.yml` does not provide what they need (variables,
compose overlays, `gitleaks` on `PATH`).

| Test file | Skipped when |
| :--- | :--- |
| `tests/integration/test_smoke_real_llm.py` (real LLM) | `DAK_SMOKE_REAL_LLM` is not `1`. One test in it, `test_minimal_overhead_matches_direct_call`, also skips when neither `CLOUD_MODEL_NAME` nor `LOCAL_MODEL_NAME` is set, when `DAK_SMOKE_CREDENTIAL_IN_DOTENV=1`, or when `litellm` is not installed. |
| `tests/integration/test_mode_switch_eval.py` (real LLM) | `DAK_SMOKE_REAL_LLM` is not `1`. |
| `tests/integration/test_bff_ui.py` (real LLM, browser) | `DAK_SMOKE_REAL_LLM` is not `1`, or `playwright` cannot be imported. |
| `tests/integration/test_sandbox_isolation.py` (session sandbox) | `DAK_SANDBOX_DOCKER_TESTS` is not `1` (it needs `docker-compose.sandbox.yml`). When it is, the TTL test still skips if `SANDBOX_TTL_SECONDS` is above `10` (default `900`), and the runtime test if `SANDBOX_RUNTIME` is empty. |
| `tests/integration/test_command_sandbox.py` (srt) | `MCP_COMMAND_SANDBOX` in the running `mcp-server` is unset or `off` (`docker-compose.command-sandbox.yml` sets it to `srt`). |
| `cli/tests/test_mode_switch_integration.py` (`unit` job) | `DAK_AGENT_URL` is not set. |
| `scripts/security/test_check.py`, `scripts/security/test_hooks.py` (the tests that run the real `gitleaks`; `unit` job) | `gitleaks` is not on `PATH` (`ci.yml` does not install it; its `secrets` job runs gitleaks from a container image). |

For `tests/integration/`, the CI log shows each skip with its reason (`-ra` in
`tests/integration/pyproject.toml`).

### Adding a feature's test services

The integration stack is `docker-compose.yml`, `docker-compose.test.yml`, then every
`compose/test/*.yml` in name order; `scripts/compose_files.sh test` lists them for
`COMPOSE_FILE`. A feature's test services and its values in the default `agent`
service (`environment`, `depends_on` in the map form, `volumes`) go into one new file,
`compose/test/<feature>.yml`; do not edit the existing files. Compose merges the
`agent` entries across the files. An optional overlay goes after the list:
`COMPOSE_FILE=$(./scripts/compose_files.sh test):docker-compose.local-llm.yml`.

## Test Scenarios

### 1. Default Behavior (Baseline)
**Configuration**:
- `ENABLE_AP2_PROTOCOL=false`
- `ENABLE_A2A_CONSUMER=false`
- `ENABLE_ENFORCER_MODE=false`

**Expected Behavior**:
- Agent behaves as a standard chatbot with basic tools (filesystem, etc.).
- Does **not** attempt to pay for services.
- Responds to "How are you?" with natural language.

### 2. Experimental Mode (Current Demo)
**Configuration**:
- `ENABLE_AP2_PROTOCOL=true`
- `ENABLE_A2A_CONSUMER=true`
- `SOLANA_USE_MOCK=true`
- `AGENT_INSTRUCTION` includes "Payment Policy..."

**Expected Behavior**:
- **AP2 Flow**: Can request premium services from `agent-provider`, receive `PaymentRequired` error, check balance, and pay.
- **A2A**: Can communicate with other agents.
- **Mock Wallet**: Balance shows 1000 SOL (initially).

### 3. Enforcer Mode
**Configuration**:
- `ENABLE_ENFORCER_MODE=true`

**Expected Behavior**:
- Agent **must** use a tool for every turn.
- Direct text responses are rejected by the validator.

### 4. Anthropic Message Threads
**Configuration** (`compose/test/message-threads.yml`, service `agent-message-threads`, host port 8020):
- `DAK_ANTHROPIC_MESSAGE_THREADS=true`, model `anthropic/fake-claude` (the fake LLM's `/v1/messages`)
- `MODEL_CONTEXT_WINDOW=4000`, `DAK_COMPACTION_INTERVAL=3`

**Expected Behavior** (`tests/integration/test_message_threads.py`, read from the fake LLM's request log):
- Setting off (the default `agent`): every request of a tool loop is whole, with no `thread` and no beta header.
- Setting on: the first request is a `create` with `system` and `tools`; later ones are `continue` with only the new messages.
- After a mode switch, and in the first invocation after a compaction: the request is a whole `create`.
- A thread that expired mid-turn (`POST /threads/expire`): the `continue` is answered 404, the agent sends the whole request again as a `create`, and the reply arrives.

### 5. Mode switching off
**Configuration** (`compose/test/mode-switch.yml`, service `agent-no-modeswitch`, host port 8021):
- `DISABLE_MODE_SWITCHING=true` (default `false`), model `openai/fake-no-modeswitch`

**Expected Behavior** (`tests/integration/test_mode_switch_toggle.py`, read from the fake LLM's request log):
- Switching on (the default `agent`): a `switch_mode` call is followed by one more model call, the Meta-Agent's, so a turn of a tool call and a text answer makes 3 requests.
- Switching off (`DISABLE_MODE_SWITCHING=true`): the same turn makes 2 requests; `switch_mode` runs but no Meta-Agent call is made and the instruction and tools stay as they were.

### 6. MCP file transfer extension
**Configuration** (`compose/test/mcp-files.yml`): `mcp-server-files` (`MCP_FILES_MAX_INLINE_BYTES=1048576`, no host port), `agent-mcp-files` (host port 8022, model `openai/fake-mcp-files`) and `agent-legacy-mcp-files` (host port 8023, `ADK_ENABLE_MCP_MODERN_PROTOCOL=0`, model `openai/fake-mcp-files-legacy`), both on `mcp-server-files`.

**Expected Behavior** (`tests/integration/test_mcp_file_uploads.py`, read from the fake LLM's request log and `mcp-server-files`' workspace):
- `agent-mcp-files`: a file attached to the turn is in no model request (one line with its id, name, type and size is); when the model names the id to `save_uploaded_file` and the call is approved, the same bytes are in the server's workspace. An id that is not an attachment is answered with an error observation and nothing is written.
- The default `agent` (its `mcp-server` does not advertise the extension) and `agent-legacy-mcp-files` (the pre-2026 MCP session): the attachment is in the model request, as before.

### 7. MCP Events extension
**Configuration** (`compose/test/mcp-events.yml`): `mcp-server-events` (`MCP_EXPERIMENTAL_EVENTS=true`, host port 8094) and `agent-mcp-events` (host port 8024, `MCP_EXPERIMENTAL_EVENTS=true`, model `openai/fake-mcp-events`) on it. Both run the images of the default `mcp-server` and `agent`.

**Expected Behavior** (`tests/integration/test_mcp_events.py`, read from the agent's `poll_events` function responses):
- The first `poll_events` only starts watching (`started: true`, no events). After another client writes a file through the 2026-07-28 `tools/call write_file` on `mcp-server-events`, the next `poll_events` of the same session returns that file's path.

### 8. MCP Skills extension
**Configuration** (`compose/test/mcp-skills.yml`): `mcp-skills-server` (`tests/integration/skills_server/app.py`, one skill `greeting` and one tool `greet`, host port 8095) and `agent-mcp-skills` (host port 8025, `MCP_EXPERIMENTAL_SKILLS=true`, model `openai/fake-mcp-skills`, the server added to `agent_config.d/mcp_servers/`). Both run the image of the default `agent`.

**Expected Behavior** (`tests/integration/test_mcp_skills.py`, read from the agent's function responses, `/approvals` and the fake LLM's request log):
- `list_skills` shows `mcp:skills-server/greeting@<digest>` and its description. `enable_skill` of that id waits in `/approvals`.
- Approved `once`: the body is in the tool result and in no system instruction; the next `greet` call waits for its own approval and returns the server's reply.
- Rejected: the model receives neither the body nor `greet`.

## Browser Verification Plan (Manual/Agentic)

The following scenarios must be verified via the BFF web UI (`http://localhost:8002`) to ensure the user experience is correct.

1.  **Basic Chat & Tool Usage**:
    - Input: "Hello" -> Response: Greeting.
    - Input: "List files in current directory" -> Response: Tool execution result.
2.  **AP2 Payment Flow (Happy Path)**:
    - Input: "Ask agent_provider for premium analysis on AI."
    - Expected: Agent contacts provider -> Provider asks for payment -> Agent checks balance -> Agent pays -> Provider delivers report.
3.  **Insufficient Funds (Edge Case)**:
    - *Requires modifying mock balance to 0.*
    - Input: "Ask agent_provider for premium analysis."
    - Expected: Agent checks balance -> Reports insufficient funds -> Asks user for guidance.
