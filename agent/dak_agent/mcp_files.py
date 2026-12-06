"""Client side of the MCP file transfer extension `io.modelcontextprotocol/files` (a draft).

Against an MCP server that advertises the extension with a positive `maxInlineBytes`, a file the
user (or the caller) attached stays out of the model's context: the model sees one line with the
file's id, name, type and size, names the id in a tool argument the server marked `x-mcp-file`, and
the bytes are put into that argument just before the call goes to the server. Nothing here is
switched on by the agent: a server that does not advertise the extension, and a session on the old
handshake, get the same requests as before (docs/design/mcp-2026-07-28.md).

The pieces: `apply_patches()` (patches.py) wraps three `ClientSession` methods with `declare`,
`mark_tools` and `take_pending`; `FileUploadPlugin` rewrites the model request and checks the ids.
Only inline transfer; `x-mcp-file` is read on top-level arguments only.
"""
import base64
import copy
import hashlib
import logging
import time
from contextvars import ContextVar
from typing import Any, Optional

from google.adk.plugins.base_plugin import BasePlugin
from google.adk.tools.mcp_tool import McpTool, McpToolset, StreamableHTTPConnectionParams
from google.genai import types
from mcp import types as mcp_types

from . import call_config

logger = logging.getLogger(__name__)

FILES_EXTENSION = "io.modelcontextprotocol/files"
# On a listed tool's `_meta`, set by `mark_tools`: the tool came from a session that advertised
# the extension, with this maxInlineBytes. It never leaves this process.
INLINE_LIMIT_META = "dak_agent/files.maxInlineBytes"

# Set by FileUploadPlugin once it kept attachments out of a model request of this turn: a request
# built past the plugins (AdaptiveAgent._regenerate_reply) does the same. `temp:` = this turn only.
STATE_HIDDEN = "temp:dak_files_hidden"

# After the default MCP server could not be asked what it advertises, it is not asked again for
# this long: a model call does not wait on an unreachable server each time.
PROBE_RETRY_SECONDS = 60.0

# The tool call being made, from `before_tool_callback` to the `call_tool` wrapper: its tool,
# its file arguments' names and the conversation's attachments.
# A box that is emptied, not a value that is re-set, so a copied context (a task) empties it too.
_PENDING: ContextVar[Optional[dict]] = ContextVar("dak_mcp_files_pending", default=None)


def inline_limit(result: Any) -> int:
    """The `maxInlineBytes` a `server/discover` result advertises for the extension, else 0.

    0 for the old handshake's result (the extension is for 2026-07-28 and later), for a server that
    does not advertise inline transfer, and for a `revision` (this code knows only the initial one,
    which has none)."""
    if not isinstance(result, mcp_types.DiscoverResult):
        return 0
    settings = (result.capabilities.extensions or {}).get(FILES_EXTENSION)
    if not isinstance(settings, dict) or "revision" in settings:
        return 0
    limit = settings.get("maxInlineBytes", 0)
    return limit if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0 else 0


def advertised(session) -> int:
    """`inline_limit` of the server this session is connected to."""
    return inline_limit(session.discover_result)


def declare(session, result) -> None:
    """Before `adopt` builds what later requests declare: add the extension, for an advertising server only."""
    if inline_limit(result):
        session._extensions = {**(session._extensions or {}), FILES_EXTENSION: {}}


def file_args(input_schema: Optional[dict]) -> list[str]:
    """The names of the arguments a tool's input schema marks with `x-mcp-file`."""
    properties = (input_schema or {}).get("properties") or {}
    return [name for name, schema in properties.items() if isinstance(schema, dict) and "x-mcp-file" in schema]


def mark_tools(session, tools) -> None:
    """Put the session's `maxInlineBytes` on each listed tool that has a file argument.

    A mark that came from the server is dropped first: only this function sets it."""
    limit = advertised(session)
    for tool in tools:
        if tool.meta and INLINE_LIMIT_META in tool.meta:
            tool.meta = {key: value for key, value in tool.meta.items() if key != INLINE_LIMIT_META}
        if limit and file_args(tool.input_schema):
            tool.meta = {**(tool.meta or {}), INLINE_LIMIT_META: limit}


def tool_limit(tool) -> int:
    """The mark `mark_tools` left on an ADK tool, else 0."""
    if not isinstance(tool, McpTool):
        return 0
    return (tool.raw_mcp_tool.meta or {}).get(INLINE_LIMIT_META, 0)


def model_schema(input_schema: dict) -> dict:
    """The input schema the model sees: each file argument takes only an attached file's id."""
    schema = copy.deepcopy(input_schema)
    for name in file_args(schema):
        schema["properties"][name] = {
            "type": "object",
            "description": "An attached file: the id from its `[attached file id=...]` line.",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        }
    return schema


def file_id(data: bytes) -> str:
    """An attachment's id: from its bytes, so it is the same in every request of the conversation."""
    return "file-" + hashlib.sha256(data).hexdigest()[:16]


def attachments(session) -> dict[str, types.Blob]:
    """The files the user (or the caller) attached in this conversation, by id."""
    found = {}
    for event in session.events:
        if event.author != "user" or not event.content:
            continue
        for part in event.content.parts or []:
            if part.inline_data and part.inline_data.data:
                found[file_id(part.inline_data.data)] = part.inline_data
    return found


def placeholder(blob: types.Blob) -> str:
    """What the model sees instead of an attachment's bytes."""
    return (f"[attached file id={file_id(blob.data)} name={blob.display_name or 'unnamed'} "
            f"mimeType={blob.mime_type or 'application/octet-stream'} size={len(blob.data)}]")


def fill_file_args(args: dict, names: list[str], attached: dict[str, types.Blob], limit: int) -> dict[str, dict]:
    """A `FileInput` with its bytes for each file argument the call names; ValueError if one cannot be sent.

    The id is all that is taken from the model's argument. A missing optional argument is left out."""
    files = {}
    for name in names:
        if args.get(name) is None:
            continue
        wanted = args[name].get("id") if isinstance(args[name], dict) else None
        blob = attached.get(wanted) if isinstance(wanted, str) else None
        if blob is None:
            known = ", ".join(attached) or "none"
            raise ValueError(f"'{name}' must be {{\"id\": <id of an attached file>}}; {wanted!r} is not one. "
                             f"Attached files: {known}.")
        files[name] = {"id": wanted, "name": blob.display_name or wanted,
                       "mimeType": blob.mime_type or "application/octet-stream", "size": len(blob.data),
                       "data": base64.b64encode(blob.data).decode("ascii")}
    total = sum(f["size"] for f in files.values())
    if total > limit:
        raise ValueError(f"the files are {total} bytes in total; the server accepts {limit} bytes in one call")
    return files


def hide_attachments(contents: list, session) -> list:
    """`contents` with each attachment of the conversation replaced by its `placeholder` line."""
    attached = attachments(session)
    hidden = []
    for content in contents:
        parts = [types.Part(text=placeholder(p.inline_data))
                 if p.inline_data and p.inline_data.data and file_id(p.inline_data.data) in attached else p
                 for p in content.parts or []]
        changed = any(new is not old for new, old in zip(parts, content.parts or []))
        hidden.append(types.Content(role=content.role, parts=parts) if changed else content)
    return hidden


def take_pending(tool_name: str, limit: int, arguments: Optional[dict]) -> Optional[dict[str, dict]]:
    """The files for this call, once, and only for a server that takes them (`limit` > 0).

    They are made from `arguments`, the ones going out: a callback after `before_tool_callback`
    (a PreToolUse hook) may have rewritten what the model wrote. A file argument that names no
    attachment, and files over the limit, get no bytes: the server answers such a call itself."""
    box = _PENDING.get()
    if not box:
        return None
    name, names, attached = box.pop("tool", None), box.pop("names", None), box.pop("attached", None)
    if name != tool_name or not names or not limit or not isinstance(arguments, dict):
        return None
    try:
        return fill_file_args(arguments, names, attached or {}, limit) or None
    except ValueError:
        return None


class FileUploadPlugin(BasePlugin):
    """Keeps attachments out of the model request and sends them where the model names them.

    `mcp_url` is the agent's default MCP server. The agent lists that server's tools to the
    model only once a skill enables them, so whether an attachment is kept out cannot wait for
    a file tool to be in the request: the server is asked once what it advertises."""

    def __init__(self, mcp_url: Optional[str] = None):
        super().__init__(name="dak_mcp_file_upload")
        self._mcp_url = mcp_url
        self._server_limit: Optional[int] = None  # None until the server has answered
        self._retry_at = 0.0  # time.monotonic() before which an unreachable server is not asked again

    async def _default_server_limit(self) -> int:
        """The largest mark on the default server's tools: positive when it takes files inline."""
        if self._server_limit is None and self._mcp_url and time.monotonic() >= self._retry_at:
            toolset = McpToolset(connection_params=StreamableHTTPConnectionParams(url=self._mcp_url))
            try:
                self._server_limit = max((tool_limit(tool) for tool in await toolset.get_tools()), default=0)
            except Exception as e:  # unreachable now: attachments stay as they are; asked again later
                self._retry_at = time.monotonic() + PROBE_RETRY_SECONDS
                logger.warning(f"Could not ask the MCP server about the files extension: {type(e).__name__}")
            finally:
                await toolset.close()
        return self._server_limit or 0

    async def before_model_callback(self, *, callback_context, llm_request):
        marked = {name for name, tool in llm_request.tools_dict.items() if tool_limit(tool)}
        for tool in (llm_request.config.tools if llm_request.config else None) or []:
            for declaration in getattr(tool, "function_declarations", None) or []:
                # ADK's default form (JSON_SCHEMA_FOR_FUNC_DECL). Without it the model still sees
                # the server's schema; what it writes beside the id is not sent either way.
                if declaration.name in marked and declaration.parameters_json_schema:
                    declaration.parameters_json_schema = model_schema(declaration.parameters_json_schema)
        if not marked:
            # No file tool in this request. The attachment is still kept out when a skill can
            # enable one later in the turn — not when the call brought its own tool list
            # (`dak:tools`): the model could then neither read the file nor send it.
            fixed = call_config.resolve_dak_settings(callback_context).get(call_config.STATE_CALL_TOOLS) is not None
            if fixed or not attachments(callback_context.session) or not await self._default_server_limit():
                return None
        callback_context.state[STATE_HIDDEN] = True
        llm_request.contents = hide_attachments(llm_request.contents or [], callback_context.session)
        return None

    async def before_tool_callback(self, *, tool, tool_args, tool_context):
        _PENDING.set(None)
        limit = tool_limit(tool)
        if not limit:
            return None
        names, attached = file_args(tool.raw_mcp_tool.input_schema), attachments(tool_context.session)
        try:
            fill_file_args(tool_args, names, attached, limit)  # what the model named can be sent
        except ValueError as e:
            return {"error": str(e)}
        # Not into tool_args: later plugins, after-tool callbacks and the tool's trace span see
        # those. The bytes join the arguments in ClientSession.call_tool (patches.py).
        _PENDING.set({"tool": tool.name, "names": names, "attached": attached})
        return None
