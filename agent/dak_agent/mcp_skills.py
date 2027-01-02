"""Skills that MCP servers distribute (`io.modelcontextprotocol/skills`, SEP-2640).

Off unless `MCP_EXPERIMENTAL_SKILLS=true`. Names, descriptions, bodies and tool names come
from the server and are untrusted. Listing reads no file. A body is read only by
`load_server_skill`, which `enable_skill` reaches after the user approved the id
(`PermissionPlugin`, `enable_skill mcp:*`): it lists again and reads only an entry whose
files still have the digest in that id. Nothing is cached.
"""
import asyncio
import hashlib
import json
import logging
import os

import anyio
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.extensions.skills.client import SkillsClientExtension, SkillVerificationError
from mcp.extensions.skills.types import EXTENSION_ID

from . import skill_tools
from .mcp_headers import session_key_header

logger = logging.getLogger(__name__)

TIMEOUT_S = 10.0  # one connection: list, and for an approved skill the read


def enabled() -> bool:
    return os.getenv("MCP_EXPERIMENTAL_SKILLS") == "true"


def servers(agent) -> dict:
    """name -> {url, headers?, send_session_key?}: the default server and the HTTP
    servers of agent_config.yaml (`default` is taken by the default server)."""
    found = {"default": {"url": agent.mcp_url, "send_session_key": True}}
    for name, cfg in agent.mcp_servers.items():
        if cfg.get("type", "http") == "http" and cfg.get("url"):
            found.setdefault(name, cfg)
    return found


def skill_id(server: str, skill) -> str:
    """`mcp:<server>/<name>@<digest>`; the digest covers the uri, digest and size of every file."""
    files = sorted([r.uri, r.digest, r.size] for r in skill.resources)
    return f"mcp:{server}/{skill.name}@{hashlib.sha256(json.dumps(files).encode()).hexdigest()[:32]}"


def _one_line(text: str) -> str:
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())


async def _with_server(cfg: dict, tool_context, use):
    """Connect to one server and return `use(client, its skills)`. A server without the
    extension has none. Skills without digests (`dynamic`) are left out: an approval
    could not be tied to their content."""
    headers = dict(cfg.get("headers") or {})
    if cfg.get("send_session_key"):
        headers.update(session_key_header(tool_context))
    with anyio.fail_after(TIMEOUT_S):
        async with skill_tools._no_redirect_http_client(headers=headers) as http:
            async with Client(streamable_http_client(cfg["url"], http_client=http),
                              extensions=[SkillsClientExtension()]) as client:
                skills = []
                if EXTENSION_ID in (client.server_capabilities.extensions or {}):
                    listed = await client.extension(SkillsClientExtension).list_skills()
                    skills = [s for s in listed.skills if s.resources != "dynamic"]
                return await use(client, skills)


async def list_server_skills(agent, tool_context) -> list:
    """The lines `list_skills` shows: `- <id>: <description>` for every server's skills."""
    async def lines(server, cfg):
        async def describe(_client, skills):
            return [f"- {skill_id(server, s)}: {_one_line(s.description)}" for s in skills]

        try:
            return await _with_server(cfg, tool_context, describe)
        except Exception as e:
            logger.warning("Could not list the skills of MCP server '%s': %s", server, type(e).__name__)
            return [f"- (the skills of MCP server '{server}' could not be listed)"]

    found = await asyncio.gather(*(lines(name, cfg) for name, cfg in servers(agent).items()))
    return [line for group in found for line in group]


async def load_server_skill(agent, tool_context, wanted: str) -> dict:
    """{"server", "instructions", "tools"} of the skill with exactly this id, else {"error"}.
    The server's own error text is not passed on: it is not the content the user approved."""
    server = wanted.removeprefix("mcp:").rpartition("/")[0]
    cfg = servers(agent).get(server)
    not_found = {"error": f"MCP skill '{wanted}' not found or changed; call list_skills again"}
    if cfg is None:
        return not_found

    async def read(client, skills):
        skill = next((s for s in skills if skill_id(server, s) == wanted), None)
        if skill is None:
            return not_found
        try:
            # Size and SHA-256 are checked against the entry whose digest is in the id.
            body = (await client.extension(SkillsClientExtension).read_file(skill)).text
        except SkillVerificationError as e:
            return {"error": f"MCP skill '{wanted}' failed verification: {_one_line(str(e))[:300]}"}
        names, cursor = [], None
        while client.server_capabilities.tools is not None:
            page = await client.list_tools(cursor=cursor)
            names += [t.name for t in page.tools]
            cursor = page.next_cursor
            if cursor is None:
                break
        return {"server": server, "instructions": body, "tools": names}

    try:
        return await _with_server(cfg, tool_context, read)
    except Exception as e:
        logger.warning("Could not load a skill of MCP server '%s': %s", server, type(e).__name__)
        return {"error": f"Could not load MCP skill '{wanted}': {type(e).__name__}"}
