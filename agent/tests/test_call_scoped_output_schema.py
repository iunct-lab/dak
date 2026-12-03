"""PBI #137 acceptance criteria 2 and 3: a `dak:output_schema` passed with a
call puts a structured-output spec on that call's LLM request, and a reply
that does not match it comes back as a structured failure.
Same `Runner` + recording `BaseLlm` technique as
`test_call_scoped_instruction.py`."""
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from google.genai import types

from dak_agent.skill_registry import SkillRegistry

SCHEMA = {"type": "object", "properties": {"date": {"type": "string"}}, "required": ["date"]}


@pytest.fixture(autouse=True)
def no_remote_mcp_discovery():
    with patch("dak_agent.remote_tools.discover_remote_tools", AsyncMock(return_value={})):
        yield


def _recording_llm(reply='{"date": "2026-09-22"}', replies=None):
    """Answers `replies` in turn (the last one repeats), or always `reply`;
    an exception in `replies` is raised instead."""
    from google.adk.models._capabilities import LlmCapabilities
    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.llm_response import LlmResponse

    requests = []

    class RecordingLlm(BaseLlm):
        @property
        def capabilities(self) -> LlmCapabilities:
            # What DAK's LiteLlm reports: structured output alongside tools.
            return LlmCapabilities(output_schema_and_tools=True)

        async def generate_content_async(self, llm_request, stream=False):
            requests.append(llm_request)
            text = replies[min(len(requests), len(replies)) - 1] if replies else reply
            if isinstance(text, Exception):
                raise text
            yield LlmResponse(content=types.Content(
                role="model", parts=[types.Part(text=text)]))

    return RecordingLlm(model="recording"), requests


def _app(llm):
    from google.adk.apps import App

    from dak_agent.adaptive_agent import AdaptiveAgent

    agent = AdaptiveAgent(model=llm, name="dak_agent", instruction="Base instruction.", tools=[])
    agent.skill_registry = MagicMock(spec=SkillRegistry)
    agent.skill_registry.get_skill.return_value = None
    agent.skill_registry.list_skills.return_value = []
    return App(name="dak_agent", root_agent=agent)


async def _run(app, sessions, session_id, state_delta=None):
    """Returns the texts of the events the call produced."""
    from google.adk.artifacts import InMemoryArtifactService
    from google.adk.runners import Runner

    runner = Runner(app=app, session_service=sessions, artifact_service=InMemoryArtifactService())
    texts = []
    async for event in runner.run_async(
        user_id="u", session_id=session_id,
        new_message=types.Content(role="user", parts=[types.Part(text="hi")]),
        state_delta=state_delta,
    ):
        for part in (event.content.parts if event.content else []) or []:
            if part.text:
                texts.append(part.text)
    return texts


@pytest.mark.asyncio
async def test_call_output_schema_sets_structured_output_on_that_session_only():
    from google.adk.sessions import InMemorySessionService

    llm, requests = _recording_llm()
    app = _app(llm)
    sessions = InMemorySessionService()
    with_schema = await sessions.create_session(app_name="dak_agent", user_id="u")
    without_schema = await sessions.create_session(app_name="dak_agent", user_id="u")

    await _run(app, sessions, with_schema.id, state_delta={"dak:output_schema": SCHEMA})
    await _run(app, sessions, without_schema.id)

    config = requests[0].config
    assert config.response_mime_type == "application/json"
    schema = config.response_schema
    schema = schema if isinstance(schema, dict) else schema.model_dump(exclude_none=True)
    assert schema["required"] == ["date"]
    assert "date" in schema["properties"]

    assert requests[1].config.response_schema is None
    assert requests[1].config.response_mime_type is None


@pytest.mark.asyncio
async def test_reply_not_matching_output_schema_becomes_structured_failure(monkeypatch):
    from google.adk.sessions import InMemorySessionService

    monkeypatch.delenv("DAK_MAX_LLM_CALLS", raising=False)
    llm, requests = _recording_llm(reply='{"note": "missing date"}')
    app = _app(llm)
    sessions = InMemorySessionService()
    session = await sessions.create_session(app_name="dak_agent", user_id="u")

    texts = await _run(app, sessions, session.id, state_delta={"dak:output_schema": SCHEMA})

    # Regenerated up to the default limit, then the failure keeps #137's name.
    failure = json.loads(texts[-1])
    assert failure["error"] == "output_schema_validation_failed"
    assert [i["path"] for i in failure["issues"]] == ["date"]
    assert failure["attempts"] == len(requests) == 3
    assert failure["last_response"] == '{"note": "missing date"}'


@pytest.mark.asyncio
async def test_reply_matching_output_schema_is_returned_unchanged():
    from google.adk.sessions import InMemorySessionService

    llm, _ = _recording_llm(reply='{"date": "2026-09-22"}')
    app = _app(llm)
    sessions = InMemorySessionService()
    session = await sessions.create_session(app_name="dak_agent", user_id="u")

    texts = await _run(app, sessions, session.id, state_delta={"dak:output_schema": SCHEMA})

    assert texts[-1] == '{"date": "2026-09-22"}'


@pytest.mark.asyncio
async def test_reply_without_output_schema_is_not_validated():
    from google.adk.sessions import InMemorySessionService

    llm, _ = _recording_llm(reply="plain text, not JSON")
    app = _app(llm)
    sessions = InMemorySessionService()
    session = await sessions.create_session(app_name="dak_agent", user_id="u")

    assert (await _run(app, sessions, session.id))[-1] == "plain text, not JSON"


@pytest.mark.asyncio
async def test_empty_output_schema_still_requires_json():
    """`{}` accepts any JSON value, but a non-JSON reply must still fail."""
    from google.adk.sessions import InMemorySessionService

    llm, _ = _recording_llm(reply="plain text, not JSON")
    app = _app(llm)
    sessions = InMemorySessionService()
    session = await sessions.create_session(app_name="dak_agent", user_id="u")

    texts = await _run(app, sessions, session.id, state_delta={"dak:output_schema": {}})

    assert json.loads(texts[-1])["error"] == "output_schema_validation_failed"


INSPECTION = {"dak:inspection": {"json_schema": SCHEMA}}


async def _inspected_run(replies, state_delta=INSPECTION):
    from google.adk.sessions import InMemorySessionService

    llm, requests = _recording_llm(replies=replies)
    app = _app(llm)
    sessions = InMemorySessionService()
    session = await sessions.create_session(app_name="dak_agent", user_id="u")
    return await _run(app, sessions, session.id, state_delta=state_delta), requests


def _request_text(request) -> str:
    return "\n".join(p.text for c in request.contents for p in c.parts or [] if p.text)


@pytest.mark.asyncio
async def test_inspection_passing_on_first_try_calls_the_llm_once():
    texts, requests = await _inspected_run(['{"date": "2026-09-22"}'])

    assert texts[-1] == '{"date": "2026-09-22"}'
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_inspection_retry_succeeds_on_second_attempt():
    texts, requests = await _inspected_run(['{"note": "missing date"}', '{"date": "2026-09-22"}'])

    assert texts[-1] == '{"date": "2026-09-22"}'
    assert len(requests) == 2
    retry = _request_text(requests[1])
    # The user's question, the failed reply and the inspection's error.
    assert "hi" in retry and '{"note": "missing date"}' in retry and "'date' is a required property" in retry
    assert "Base instruction." in requests[1].config.system_instruction


@pytest.mark.asyncio
async def test_inspection_retry_gives_up_after_limit(monkeypatch):
    monkeypatch.delenv("DAK_MAX_LLM_CALLS", raising=False)
    texts, requests = await _inspected_run(['{"note": "missing date"}'], {**INSPECTION, "dak:max_llm_calls": 2})

    failure = json.loads(texts[-1])
    assert failure["error"] == "inspection_failed"
    assert failure["attempts"] == len(requests) == 2
    assert failure["last_response"] == '{"note": "missing date"}'
    assert [i["path"] for i in failure["issues"]] == ["date"]


@pytest.mark.asyncio
async def test_inspection_retry_fails_closed_when_the_model_call_raises():
    texts, requests = await _inspected_run(['{"note": "missing date"}', RuntimeError("model down")])

    failure = json.loads(texts[-1])
    assert failure["error"] == "inspection_failed"
    assert "model down" in failure["issues"][-1]["message"]


@pytest.mark.asyncio
async def test_inspection_endpoint_down_is_not_a_reason_to_regenerate(monkeypatch):
    import httpx

    monkeypatch.setenv("DAK_ALLOWED_INSPECTION_URLS", "http://caller/v")
    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(side_effect=httpx.ConnectError("refused")))
    texts, requests = await _inspected_run(['{"date": "x"}'], {"dak:inspection": {"http": {"url": "http://caller/v"}}})

    failure = json.loads(texts[-1])
    assert failure["error"] == "inspection_failed" and failure["attempts"] == len(requests) == 1
    assert "inspection endpoint error" in failure["issues"][0]["message"]


@pytest.mark.asyncio
async def test_inspection_endpoint_not_allowed_is_refused_before_any_llm_call(monkeypatch):
    monkeypatch.delenv("DAK_ALLOWED_INSPECTION_URLS", raising=False)
    texts, requests = await _inspected_run(['{"date": "x"}'], {"dak:inspection": {"http": {"url": "http://caller/v"}}})

    assert json.loads(texts[-1])["error"] == "inspection_url_not_allowed"
    assert requests == []


class TestReplyEligibility:
    """Only a complete, final text reply is validated (`_retry_on_inspection_failure`)."""

    def _check(self, response, schema=SCHEMA):
        import asyncio

        from dak_agent.adaptive_agent import AdaptiveAgent

        agent = AdaptiveAgent(model="test-model", name="dak_agent", instruction="x", tools=[])
        return asyncio.run(agent._retry_on_inspection_failure(response, MagicMock(), {"dak:output_schema": schema}))

    @staticmethod
    def _response(*parts, partial=None):
        from google.adk.models.llm_response import LlmResponse

        return LlmResponse(content=types.Content(role="model", parts=list(parts)), partial=partial)

    def test_tool_call_turn_is_not_validated(self):
        call = types.Part(function_call=types.FunctionCall(name="t", args={}))
        assert self._check(self._response(types.Part(text="let me look"), call)) is None

    @staticmethod
    def _set_model_response(reply):
        # ADK's shape for the dict schema DAK passes: the reply under `response`.
        return types.Part(function_call=types.FunctionCall(name="set_model_response", args={"response": reply}))

    def test_set_model_response_declares_the_reply_under_response(self):
        from google.adk.tools.set_model_response_tool import SetModelResponseTool

        declaration = SetModelResponseTool(SCHEMA)._get_declaration()
        schema = declaration.parameters_json_schema or declaration.parameters.model_dump(exclude_none=True)
        assert list(schema["properties"]) == ["response"]

    @staticmethod
    def _context(output_schema=SCHEMA, structured_with_tools=False):
        """A context whose live agent is a real AdaptiveAgent that ADK gives the
        `set_model_response` tool (output schema + tools, the model cannot do both)."""
        from google.adk.models._capabilities import LlmCapabilities
        from google.adk.models.base_llm import BaseLlm

        from dak_agent.adaptive_agent import AdaptiveAgent

        class Llm(BaseLlm):
            @property
            def capabilities(self) -> LlmCapabilities:
                return LlmCapabilities(output_schema_and_tools=structured_with_tools)

            async def generate_content_async(self, llm_request, stream=False):
                raise NotImplementedError

        def lookup() -> str:
            """A tool."""
            return "x"

        live = AdaptiveAgent(model=Llm(model="m"), name="dak_agent", instruction="x", tools=[lookup])
        live.output_schema = output_schema
        context = MagicMock()
        context._invocation_context.agent = live
        return context

    def _check_regenerating(self, response, replies, schema=SCHEMA, inspection=None, context=None):
        import asyncio

        from dak_agent.adaptive_agent import AdaptiveAgent

        agent = AdaptiveAgent(model="test-model", name="dak_agent", instruction="x", tools=[])
        regenerate = AsyncMock(side_effect=[self._response(types.Part(text=t)) for t in replies])
        settings = {"dak:output_schema": schema, "dak:inspection": inspection}
        with patch.object(agent, "_regenerate_reply", regenerate):
            result = asyncio.run(agent._retry_on_inspection_failure(
                response, context or self._context(output_schema=schema), settings))
        return result, regenerate

    def test_valid_set_model_response_passes(self):
        result, regenerate = self._check_regenerating(
            self._response(self._set_model_response({"date": "2026-09-22"})), [])
        assert result is None and regenerate.await_count == 0

    def test_invalid_set_model_response_is_regenerated(self):
        result, regenerate = self._check_regenerating(
            self._response(self._set_model_response({"note": "x"})), ['{"date": "2026-09-22"}'])
        assert result.content.parts[0].text == '{"date": "2026-09-22"}'
        # The regeneration is shown the reply inside `response` as the failed reply.
        assert regenerate.await_args.args[2] == '{"note": "x"}'

    @pytest.mark.parametrize("inspection,error", [(None, "output_schema_validation_failed"),
                                                  ({"http": {"url": "http://caller/v"}}, "inspection_failed")])
    def test_always_invalid_set_model_response_fails_at_the_limit(self, inspection, error):
        from dak_agent import call_config

        bad = ['{"note": "y"}'] * 2
        with patch("dak_agent.call_config.run_inspection", AsyncMock(return_value=[{"path": "", "message": "no"}])):
            result, regenerate = self._check_regenerating(
                self._response(self._set_model_response({"note": "x"})), bad,
                schema=SCHEMA if inspection is None else {}, inspection=inspection, context=self._context(SCHEMA))
        failure = json.loads(result.content.parts[0].text)
        assert failure["error"] == error
        assert failure["attempts"] == call_config.DEFAULT_INSPECTION_RETRIES == regenerate.await_count + 1

    def test_a_lone_other_tool_call_is_not_inspected(self):
        other = types.Part(function_call=types.FunctionCall(name="t", args={"note": "x"}))
        result, regenerate = self._check_regenerating(self._response(other), [])
        assert result is None and regenerate.await_count == 0

    def test_failing_set_model_response_beside_another_tool_call_is_regenerated(self):
        other = types.Part(function_call=types.FunctionCall(name="t", args={"note": "x"}))
        result, regenerate = self._check_regenerating(
            self._response(other, self._set_model_response({"note": "x"})), ['{"date": "2026-09-22"}'])
        assert result.content.parts[0].text == '{"date": "2026-09-22"}'
        assert regenerate.await_args.args[2] == '{"note": "x"}'
        # The regeneration is told that the tool call beside the failed reply did not run.
        assert regenerate.await_args.args[3][-1] == {
            "path": "", "message": "tool calls beside set_model_response were not run: t"}

    def test_failure_beside_another_tool_call_names_the_calls_that_did_not_run(self):
        other = types.Part(function_call=types.FunctionCall(name="t", args={"note": "x"}))
        result, _ = self._check_regenerating(
            self._response(other, self._set_model_response({"note": "x"})), ['{"note": "y"}'] * 2)
        failure = json.loads(result.content.parts[0].text)
        assert failure["error"] == "output_schema_validation_failed"
        assert failure["issues"][-1]["message"] == "tool calls beside set_model_response were not run: t"

    def test_set_model_response_is_not_a_final_reply_without_an_output_schema(self):
        # Inspection only: ADK adds no `set_model_response`, so a tool of that name
        # (with no `response` argument) is an ordinary tool call.
        call = types.Part(function_call=types.FunctionCall(name="set_model_response", args={"id": 1}))
        result, regenerate = self._check_regenerating(
            self._response(call), [], schema=None, inspection={"json_schema": SCHEMA}, context=self._context(None))
        assert result is None and regenerate.await_count == 0

    def test_set_model_response_is_not_a_final_reply_when_the_model_does_both(self):
        call = types.Part(function_call=types.FunctionCall(name="set_model_response", args={"id": 1}))
        result, regenerate = self._check_regenerating(
            self._response(call), [], context=self._context(structured_with_tools=True))
        assert result is None and regenerate.await_count == 0

    def test_two_set_model_response_calls_are_regenerated(self):
        good = self._set_model_response({"date": "2026-09-22"})
        result, regenerate = self._check_regenerating(self._response(good, good), ['{"date": "2026-09-23"}'])
        assert result.content.parts[0].text == '{"date": "2026-09-23"}'
        assert regenerate.await_args.args[3] == [{"path": "", "message": "more than one set_model_response call"}]

    @pytest.mark.parametrize("schema,reply,fixed", [
        # the value is in the issue's message (a `pattern` miss quotes it)
        ({"type": "object", "properties": {"email": {"type": "string", "pattern": "^x$"}}},
         {"email": "a@example.com"}, '{"email": "x"}'),
        # the value is in the issue's path (a key of the reply)
        ({"type": "object", "additionalProperties": {"type": "string", "pattern": "^x$"}},
         {"a@example.com": "bad"}, '{"k": "x"}'),
    ])
    def test_failed_inspection_log_has_the_issue_count_but_not_the_values(self, caplog, schema, reply, fixed):
        import logging

        with caplog.at_level(logging.INFO, logger="dak_agent.adaptive_agent"):
            result, _ = self._check_regenerating(
                self._response(self._set_model_response(reply)), [fixed], schema=schema)
        assert result.content.parts[0].text == fixed
        logged = "\n".join(r.getMessage() for r in caplog.records)
        assert "Reply failed inspection (attempt 1/3): 1 issue(s), unavailable=False" in logged
        assert "a@example.com" not in logged

    def test_partial_stream_chunk_is_not_validated(self):
        assert self._check(self._response(types.Part(text='{"da'), partial=True)) is None

    def test_thought_text_is_left_out(self):
        reply = self._response(types.Part(text="thinking...", thought=True),
                               types.Part(text='{"date": "2026-09-22"}'))
        assert self._check(reply) is None

    def test_validation_error_fails_closed(self):
        """An unexpected error while validating must not let the reply through."""
        with patch("dak_agent.call_config.validate_call_output", side_effect=RuntimeError("boom")):
            failure = json.loads(self._check(self._response(types.Part(text='{"date": "x"}'))).content.parts[0].text)
        # Not regenerated either: the check itself failed, not the reply.
        assert failure["error"] == "output_schema_validation_failed" and failure["attempts"] == 1
        assert failure["issues"] == [{"path": "", "message": "validation error: boom", "unavailable": True}]
