"""File URIs (`fileData`) never go into a model request: each becomes one line of name and MIME type.

A URI from outside (A2A, a peer's reply, `/run`, a session's events) could make the model's
provider read a file with this service's credentials, or fail every later turn of a provider that
does not take it. The entrances are many and the way out is one, so the request is rewritten
there. The session's events keep what arrived.
"""
from typing import Optional

from google.adk.plugins.base_plugin import BasePlugin
from google.genai import types

MAX_FIELD_CHARS = 128  # of a name and of a MIME type: both come from outside


def _field(value: str) -> str:
    """One line with nothing that could close the quotes around it."""
    return "".join(c for c in value if c.isprintable() and c not in '"\\')[:MAX_FIELD_CHARS]


def placeholder(name: Optional[str], mime_type: Optional[str]) -> str:
    """What the model sees instead of a file's URI."""
    return (f'[file not loaded: name="{_field(name or "unnamed")}" '
            f'mime="{_field(mime_type or "application/octet-stream")}". '
            "DAK does not pass file URIs to the model; ask for the file's content instead]")


def _hide(part: types.Part) -> types.Part:
    if part.file_data:
        return types.Part(text=placeholder(part.file_data.display_name, part.file_data.mime_type))
    response = part.function_response
    if response and any(p.file_data for p in response.parts or []):
        kept = [p for p in response.parts if not p.file_data]
        return part.model_copy(update={"function_response": response.model_copy(update={"parts": kept or None})})
    return part


def hide_file_uris(contents: list) -> list:
    """`contents` with no file URI in them; a Content that has none is returned as it is."""
    hidden = []
    for content in contents:
        parts = [_hide(p) for p in content.parts or []]
        changed = any(new is not old for new, old in zip(parts, content.parts or []))
        hidden.append(types.Content(role=content.role, parts=parts) if changed else content)
    return hidden


class FileUriPlugin(BasePlugin):
    """Takes the file URIs out of every model request that goes through the plugins."""

    def __init__(self):
        super().__init__(name="dak_file_uris")

    async def before_model_callback(self, *, callback_context, llm_request):
        llm_request.contents = hide_file_uris(llm_request.contents or [])
        return None
