"""File URIs from outside never reach the model: each becomes one line of name and MIME type.

The agent side is the real one: ADK's A2A converter, Runner, session service and request
assembly, and the plugin the app registers. Only the model is fake.
"""
import asyncio
from unittest.mock import MagicMock

from a2a import types as a2a_types
from google.adk.a2a.converters.part_converter import convert_a2a_part_to_genai_part
from google.adk.agents import LlmAgent
from google.adk.apps import App
from google.adk.events import Event
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from dak_agent.adaptive_agent import AdaptiveAgent
from dak_agent.agent import app as dak_app
from dak_agent.file_uris import placeholder

URIS = ["https://files.example/secret/x.png", "gs://bucket-example/secret/x.pdf", "file-abc123"]


class RecordingLlm(BaseLlm):
    requests: list = []

    async def generate_content_async(self, llm_request, stream=False):
        self.requests.append(llm_request.model_copy(deep=True))
        yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text="done")]))


def _turn(message, history=()):
    """One turn after `history`, with the app's own file URI plugin. Returns (model requests, session events)."""
    llm = RecordingLlm(model="recording", requests=[])
    agent = LlmAgent(model=llm, name="files_agent", instruction="x")
    plugins = [plugin for plugin in dak_app.plugins if plugin.name == "dak_file_uris"]
    sessions = InMemorySessionService()
    runner = Runner(app=App(name="files", root_agent=agent, plugins=plugins), session_service=sessions)

    async def go():
        session = await sessions.create_session(app_name="files", user_id="u")
        for event in history:
            await sessions.append_event(session, event)
        async for _ in runner.run_async(user_id="u", session_id=session.id, new_message=message):
            pass
        return (await sessions.get_session(app_name="files", user_id="u", session_id=session.id)).events

    events = asyncio.run(go())
    return llm.requests, events


def _file(uri, name="x.bin", mime="application/pdf"):
    return types.Part(file_data=types.FileData(file_uri=uri, mime_type=mime, display_name=name))


def _texts(request):
    return [p.text for c in request.contents for p in c.parts or [] if p.text]


def _assert_no_uri(request):
    assert not any(p.file_data for c in request.contents for p in c.parts or [])
    dumped = request.model_dump_json()
    assert not any(uri in dumped for uri in URIS)


def test_a2a_file_uri_becomes_text():
    parts = [convert_a2a_part_to_genai_part(a2a_types.Part(url=uri, filename=f"f{i}.png", media_type="image/png"))
             for i, uri in enumerate(URIS)]
    assert [p.file_data.file_uri for p in parts] == URIS  # ADK passes the URIs on as they are

    requests, _ = _turn(types.Content(role="user", parts=[types.Part(text="look"), *parts]))

    [request] = requests
    _assert_no_uri(request)
    for i in range(len(URIS)):
        assert placeholder(f"f{i}.png", "image/png") in _texts(request)
    # ContextHarnessPlugin keeps a copy of the whole request: the URIs are replaced before it does.
    names = [plugin.name for plugin in dak_app.plugins]
    assert names.index("dak_file_uris") < names.index("dak_context_harness")


def test_uri_already_in_the_session_is_hidden():
    response_part = types.FunctionResponsePart(
        file_data=types.FunctionResponseFileData(file_uri=URIS[2], mime_type="application/pdf"))
    history = [
        Event(author="user", invocation_id="i1",
              content=types.Content(role="user", parts=[_file(URIS[0], "mine.pdf")])),
        Event(author="peer_agent", invocation_id="i1",
              content=types.Content(role="model", parts=[_file(URIS[1], "peers.pdf")])),
        Event(author="files_agent", invocation_id="i1", content=types.Content(role="model", parts=[
            types.Part(function_call=types.FunctionCall(id="fc-1", name="load", args={}))])),
        Event(author="files_agent", invocation_id="i1", content=types.Content(role="user", parts=[
            types.Part(function_response=types.FunctionResponse(
                id="fc-1", name="load", response={"ok": True}, parts=[response_part]))])),
    ]

    requests, events = _turn(types.Content(role="user", parts=[types.Part(text="go on")]), history)

    [request] = requests
    _assert_no_uri(request)
    for name in ("mine.pdf", "peers.pdf"):
        assert placeholder(name, "application/pdf") in _texts(request)
    [sent] = [p.function_response for c in request.contents for p in c.parts or [] if p.function_response]
    assert sent.response == {"ok": True} and not sent.parts
    # The history itself is as it was.
    stored = [p for e in events if e.content for p in e.content.parts or []]
    assert [p.file_data.file_uri for p in stored if p.file_data] == URIS[:2]
    [kept] = [p.function_response for p in stored if p.function_response]
    assert [p.file_data.file_uri for p in kept.parts] == URIS[2:]


def test_regenerated_reply_hides_the_uri():
    """The request that regenerates a failed reply does not go through the plugins."""
    message = types.Content(role="user", parts=[types.Part(text="read it"), _file(URIS[0], "mine.pdf")])
    llm = RecordingLlm(model="recording", requests=[])
    agent = AdaptiveAgent(model=llm, name="dak_agent", instruction="x", tools=[])
    context = MagicMock()
    context._invocation_context.agent = agent
    context.user_content = message
    context.state = {}

    asyncio.run(agent._regenerate_reply(context, None, "bad reply", [{"path": "", "message": "m"}]))

    [request] = llm.requests
    _assert_no_uri(request)
    assert placeholder("mine.pdf", "application/pdf") in _texts(request)
    assert message.parts[1].file_data.file_uri == URIS[0]  # the turn's message is not rewritten


def test_inline_data_is_kept():
    blob = types.Blob(data=b"bytes of a file", mime_type="application/pdf", display_name="in.pdf")

    requests, _ = _turn(types.Content(role="user", parts=[types.Part(inline_data=blob), _file(URIS[0])]))

    [request] = requests
    assert [p.inline_data for c in request.contents for p in c.parts or [] if p.inline_data] == [blob]


def test_placeholder_is_one_line():
    line = placeholder('a\r\nb"c\\d\u2028e.pdf' + "n" * 200, 'text/"plain"\n' + "m" * 200)

    name = ("abcde.pdf" + "n" * 200)[:128]
    mime = ("text/plain" + "m" * 200)[:128]
    assert line == (f'[file not loaded: name="{name}" mime="{mime}". DAK does not pass file URIs to the model; '
                    "ask for the file's content instead]")
    assert len(line.splitlines()) == 1
    assert placeholder(None, None).startswith('[file not loaded: name="unnamed" mime="application/octet-stream".')
