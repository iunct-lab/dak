# Agent Skills (Client-Side Skill Manager)

The **Agent Skills** system in the Decentralized Agent Kit is designed to enable **dynamic capability loading**. Instead of overwhelming the Agent (and its context window) with every possible tool at startup, "Skills" allow the Agent to discover and load specialized capabilities on demand.

## Core Concept: Client-Side Skill Manager

Unlike traditional architectures where the MCP server dictates all available tools, the **Client-Side Skill Manager** shifts control to the Agent.

*   **Skills are Definitions**: A "Skill" is simply a configuration file (YAML) on the Agent's side that groups a set of tools and instructions under a high-level name (e.g., "text-processing").
*   **Lazy Loading**: The Agent starts with a minimal footprint. It knows *about* skills but hasn't loaded their heavy instructions or tools yet.
*   **Dynamic Injection**: When a skill is enabled, the Agent dynamically fetches the required tools from the MCP server and injects the skill's specific instructions into its system prompt.

## Architecture

```mermaid
graph TD
    subgraph Agent [Adaptive Agent]
        Registry[Skill Registry]
        Prompt[System Prompt]
        Tools[Active Toolset]
        
        Registry -->|Load Definitions| YAML[agent/skills/*.yaml]
    end
    
    subgraph MCPServer [MCP Server]
        AllTools[All Available Tools]
    end
    
    User -->|1. List Skills| Agent
    Agent -->|2. Enable Skill| Registry
    Registry -->|3. Get Config| Agent
    Agent -->|4. Fetch Specific Tools| MCPServer
    MCPServer -->|5. Return Tools| Tools
    Agent -->|6. Append Instructions| Prompt
```

### Key Components

1.  **Skill Registry (`agent/dak_agent/skill_registry.py`)**:
    *   Scans `agent/skills/` for YAML definitions.
    *   Validates skill format.
    *   Acts as the catalog of available capabilities.

2.  **Skill Definitions (`agent/skills/*.yaml`)**:
    *   **Metadata**: Name, Description.
    *   **Tools**: List of MCP tool names required for this skill.
    *   **Instructions**: Markdown text explaining how to use the skill and its tools.


## Workflow

1.  **Discovery**:
    The Agent uses the `list_skills()` tool to see what's available.
    *   *Output*:
        ```
        ## Curated Skills (Recommended)
        - filesystem: Manage files and directories (list, read, write, search).
        
        ## Individual Remote Tools
        - git_status: Check status of git repository.
        - git_commit: Commit changes to git repository.
        ```

2.  **Activation**:
    The Agent (or User) calls `enable_skill("filesystem")` OR `enable_skill("git_status")`.
    *   **Curated Skill**: Loads instructions and multiple tools as defined in YAML.
    *   **Zero-Config Tool**: Loads the specific tool schema and adds a generic instruction.

3.  **Execution**:
    The Agent now has access to the tool(s) and proceeds to solve the task.

## Zero-Config Tool Discovery

In addition to defined skills, the Agent automatically connects to the MCP server at startup and fetches the metadata (name and description) of *all* available tools.

*   **No YAML Required**: You don't need to create a YAML file to use a tool provided by an MCP server.
*   **Direct Access**: The Agent can see and enable any tool exposed by the MCP server.
*   **Use Case**: Ideal for quick exploration or when using 3rd party MCP servers with many tools.

## Skills from MCP servers (experimental, off by default)

An MCP server can distribute skills of its own, together with its tools, through the Skills extension (`io.modelcontextprotocol/skills`, Beta). With `MCP_EXPERIMENTAL_SKILLS=true` in the agent's environment, the two tools above also handle them; the skills described so far (files in the agent) do not change.

*   **Which servers**: the default MCP server (`MCP_SERVER_URL`) and the Streamable HTTP servers in `agent_config.yaml` / `agent_config.d/mcp_servers/`. A server without the extension is skipped. DAK's own mcp-server distributes no skills.
*   **Discovery**: `list_skills()` adds the section `## Skills from MCP servers (untrusted; enabling one asks the user)`, one line per skill: `- mcp:<server>/<name>@<digest>: <description>`. No skill file is read.
*   **Activation**: `enable_skill("mcp:<server>/<name>@<digest>")` waits for the user's approval (`/approvals`). The body of `SKILL.md` then comes back as the tool's result, never in the system instruction, and the server's tools become available in the session. A server's tool whose name is already in use (a built-in, or a tool of another server) is not added. Calls to the server's tools follow the permission rules of that server.
*   **Changed content**: the digest covers the skill's files. A skill that changed since the listing is not enabled, and an `always` approval does not cover the new content.

A server's instructions are untrusted input, and its names and descriptions reach the model before any approval. Approve only servers and skills you trust. What is and is not protected: `docs/design/mcp-2026-07-28.md`.

## Developer Guide: Adding a New Skill

### 1. Define the Skill (Optional but Recommended)
Create a YAML file in `agent/skills/` (e.g., `git-automation.yaml`) to **group** tools and provide **rich instructions**.

```yaml
name: git-automation
description: Manage git repositories, branches, and commits.
tools:
  - git_status  # Must exist on MCP server
  - git_commit  # Must exist on MCP server
instructions: |
  # Git Automation
  Use this skill to manage the git repository.
  - Always check `git_status` before committing.
  - Write clear, conventional commit messages.
```

### 3. Verify
Restart the agent and ask: "What skills do you have?". Your new skill should appear.

## Benefits

*   **Context Optimization**: The LLM only sees tools and instructions relevant to the current task.
*   **3rd Party MCP Support**: You can define skills that map to tools provided by external MCP servers.
*   **Simplified Development**: Add simple scripts without writing complex MCP tool wrappers.
