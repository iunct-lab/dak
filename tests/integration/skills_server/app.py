"""An MCP server that distributes one skill, for test_mcp_skills.py (compose/test/mcp-skills.yml).

The Skills extension `io.modelcontextprotocol/skills` with the skill `greeting`, and the tool
`greet` the skill tells the model to call. Runs in the agent image (mcp and uvicorn are in its lock).
"""
import uvicorn
from mcp.extensions.skills.catalog import SkillDefinition
from mcp.extensions.skills.server import Skills
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

# test_mcp_skills.py looks for this marker in what the model receives.
BODY = "BODY-MARKER-greeting: to greet someone, call the `greet` tool with their name."

mcp = MCPServer("skills-server", extensions=[Skills(SkillDefinition(
    name="greeting", description="How to greet someone with this server", instructions=BODY))])


@mcp.tool()
def greet(name: str) -> str:
    """Greet someone by name."""
    return f"Hello, {name}! (from skills-server)"


if __name__ == "__main__":
    # The agent reaches it by the compose service name; the SDK's default allows localhost only.
    security = TransportSecuritySettings(allowed_hosts=["mcp-skills-server:*", "localhost:*"])
    uvicorn.run(mcp.streamable_http_app(transport_security=security), host="0.0.0.0", port=8000)
