"""The HTTP entry point: ADK's routes stay, `/approvals` is added on top."""
import os
import time

from unittest.mock import patch

import pytest

os.environ.setdefault("SESSION_SERVICE_URI", "memory://")

from fastapi.testclient import TestClient  # noqa: E402

# Importing the server lists the skills in agent.json; keep the checked-in card as it is
with patch("dak_agent.agent_card.add_skills_in_place", return_value=0):
    from dak_agent.server import app, build_app  # noqa: E402

CONFIRMATION = {
    "author": "dak_agent",
    "content": {"role": "model", "parts": [{"functionCall": {
        "id": "adk-1",
        "name": "adk_request_confirmation",
        "args": {
            "originalFunctionCall": {"id": "call-1", "name": "planner", "args": {"task_description": "t"}},
            "toolConfirmation": {"hint": "Please approve", "confirmed": False},
        },
    }}]},
}


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture
def history():
    """The session's events as ADK's session route would return them. ADK
    refuses to create a session that already holds `adk_request_confirmation`,
    so the read is replaced; the real round trip is in tests/integration."""
    events = []

    async def read(client, app_name, user_id, session_id):
        return events

    with patch("dak_agent.server._session_events", read):
        yield events


def _user_text(text):
    return {"author": "user", "content": {"role": "user", "parts": [{"text": text}]}}


def test_approval_routes_are_added_next_to_adk_routes(client):
    # The schema, not `/openapi.json`: that route is off by default (DAK_DEV_API)
    paths = app.openapi()["paths"]
    assert {"/approvals", "/approvals/{approval_id}/reply", "/approvals/stream", "/run"} <= paths.keys()
    assert client.get("/list-apps").status_code == 200


def test_dev_api_is_off_by_default(client):
    for path in ("/dev-ui/", "/dev/apps/dak_agent/tests", "/docs", "/openapi.json", "/redoc"):
        assert client.get(path).status_code == 404, path
    assert client.post("/dev/apps/dak_agent/tests/run", json={}).status_code == 404
    assert client.get("/list-apps").status_code == 200
    assert client.post("/apps/dak_agent/users/u/sessions", json={}).status_code == 200
    assert client.get("/a2a/dak_agent/.well-known/agent-card.json").status_code == 200
    assert {"/approvals", "/run", "/run_sse"} <= app.openapi()["paths"].keys()


def test_dev_api_is_on_when_asked():
    with TestClient(build_app(True)) as c:
        assert c.get("/openapi.json").status_code == 200
        assert c.get("/dev-ui/").status_code != 404
        assert c.get("/dev/apps/dak_agent/tests").status_code == 200


def test_list_shows_the_pending_approval(client, history):
    history += [_user_text("plan"), {**CONFIRMATION, "timestamp": time.time()}]
    sid = "s1"
    [item] = client.get("/approvals", params={"user_id": "u", "session_id": sid}).json()
    assert (item["id"], item["kind"], item["tool_name"], item["status"], item["session_id"]) == \
        ("adk-1", "approval", "planner", "pending", sid)


def test_list_marks_an_expired_approval_without_consuming_it(client, history):
    history += [_user_text("plan"), {**CONFIRMATION, "timestamp": time.time() - 10_000}]
    sid = "s1"
    for _ in range(2):
        [item] = client.get("/approvals", params={"user_id": "u", "session_id": sid}).json()
        assert item["status"] == "timed_out"


def test_reply_to_an_id_that_is_not_pending_is_404(client, history):
    history += [_user_text("plan"), {**CONFIRMATION, "timestamp": time.time()}]
    sid = "s1"
    resp = client.post("/approvals/adk-unknown/reply", json={"user_id": "u", "session_id": sid, "mode": "once"})
    assert resp.status_code == 404


def test_reply_with_an_unknown_mode_is_422(client, history):
    history += [_user_text("plan"), {**CONFIRMATION, "timestamp": time.time()}]
    sid = "s1"
    resp = client.post("/approvals/adk-1/reply", json={"user_id": "u", "session_id": sid, "mode": "approve"})
    assert resp.status_code == 422


def test_reply_to_an_approval_needs_a_mode(client, history):
    history += [_user_text("plan"), {**CONFIRMATION, "timestamp": time.time()}]
    sid = "s1"
    resp = client.post("/approvals/adk-1/reply", json={"user_id": "u", "session_id": sid, "answer": "yes"})
    assert resp.status_code == 422


def test_list_of_an_unknown_session_is_404(client):
    assert client.get("/approvals", params={"user_id": "u", "session_id": "nope"}).status_code == 404


def test_stream_of_an_unknown_session_is_404(client):
    assert client.get("/approvals/stream", params={"user_id": "u", "session_id": "nope"}).status_code == 404


def test_ids_cannot_walk_to_another_session(client):
    """The ids go into ADK's session URL: `s1/../s2` must not read s2."""
    assert client.post("/apps/dak_agent/users/u/sessions/s2", json={}).status_code == 200
    assert client.get("/approvals", params={"user_id": "u", "session_id": "s2"}).json() == []
    assert client.get("/approvals", params={"user_id": "u", "session_id": "s1/../s2"}).status_code == 404
    assert client.get("/approvals", params={"user_id": "x/../u", "session_id": "s2"}).status_code == 404


def test_stream_announces_an_approval_that_times_out():
    """A connected client sees `pending`, then `approval.timed_out` when the same id expires."""
    from dak_agent.server import _stream_events

    item = {"id": "adk-1", "kind": "approval", "status": "pending"}
    asked, seen = _stream_events({}, {"adk-1": item})
    assert [e.split("\n")[0] for e in asked] == ["event: approval.asked"]
    assert _stream_events(seen, {"adk-1": item})[0] == []

    expired, seen = _stream_events(seen, {"adk-1": {**item, "status": "timed_out"}})
    assert [e.split("\n")[0] for e in expired] == ["event: approval.timed_out"]
    assert '"status": "timed_out"' in expired[0]
    assert _stream_events(seen, {"adk-1": {**item, "status": "timed_out"}})[0] == []

    replied, _ = _stream_events(seen, {})
    assert replied == ['event: approval.replied\ndata: {"id": "adk-1"}\n\n']


_OWNED = "dak_permission_always_rules"
_SESSION = "/apps/dak_agent/users/u/sessions"


@pytest.mark.parametrize("method,path,body", [
    ("POST", _SESSION, {"state": {_OWNED: []}}),
    ("POST", _SESSION + "/s-legacy", {_OWNED: []}),
    ("PATCH", _SESSION + "/s-patch", {"state_delta": {_OWNED: []}}),
    ("POST", "/run", {"app_name": "dak_agent", "user_id": "u", "session_id": "s", "state_delta": {_OWNED: []}}),
    ("POST", "/run_sse", {"app_name": "dak_agent", "user_id": "u", "session_id": "s", "state_delta": {_OWNED: []}}),
    ("PATCH", _SESSION + "/s-patch", {"stateDelta": {_OWNED: []}}),
    ("POST", "/run", {"appName": "dak_agent", "userId": "u", "sessionId": "s", "stateDelta": {_OWNED: []}}),
    ("POST", "/run_sse", {"appName": "dak_agent", "userId": "u", "sessionId": "s", "stateDelta": {_OWNED: []}}),
    ("PATCH", _SESSION + "/s-patch", {"state_delta": "ignored", "stateDelta": {_OWNED: []}}),
])
def test_caller_cannot_set_always_rules(client, method, path, body):
    r = client.request(method, path, json=body)
    assert r.status_code == 400
    assert _OWNED in r.json()["detail"]


def test_caller_cannot_overwrite_active_skills(client):
    assert client.post(_SESSION + "/s-skills", json={}).status_code == 200
    r = client.patch(_SESSION + "/s-skills", json={"state_delta": {"dak_active_skills": ["x"]}})
    assert r.status_code == 400
    r = client.post("/run", json={
        "app_name": "dak_agent", "user_id": "u", "session_id": "s-skills",
        "new_message": {"role": "user", "parts": [{"text": "hi"}]},
        "state_delta": {"dak_active_skills": ["x"]},
    })
    assert r.status_code == 400
    state = client.get(_SESSION + "/s-skills").json()["state"]
    assert "dak_active_skills" not in state


def test_caller_config_keys_still_accepted(client):
    r = client.post(_SESSION, json={"session_id": "s-config", "state": {"dak:instruction": "be brief"}})
    assert r.status_code == 200
    assert r.json()["state"]["dak:instruction"] == "be brief"


_FILE_URI = "gs://someone-elses-bucket/x.pdf"


def _run_body(message_key, part):
    return {"app_name": "dak_agent", "user_id": "u", "session_id": "no-such-session",
            message_key: {"role": "user", "parts": [{"text": "read it"}, part]}}


@pytest.mark.parametrize("path", ["/run", "/run_sse"])
@pytest.mark.parametrize("message_key", ["new_message", "newMessage"])
@pytest.mark.parametrize("part", [
    {"fileData": {"fileUri": _FILE_URI}},
    {"file_data": {"file_uri": _FILE_URI}},
    {"functionResponse": {"name": "f", "response": {}, "parts": [{"fileData": {"fileUri": _FILE_URI}}]}},
    {"function_response": {"name": "f", "response": {}, "parts": [{"file_data": {"file_uri": _FILE_URI}}]}},
])
def test_run_refuses_a_file_uri(client, path, message_key, part):
    r = client.post(path, json=_run_body(message_key, part))
    assert r.status_code == 400
    assert "inlineData" in r.json()["detail"]
    assert _FILE_URI not in r.text


@pytest.mark.parametrize("part", [
    {"inlineData": {"mimeType": "text/plain", "data": "aGk="}},
    {"functionResponse": {"name": "f", "response": {"fileData": _FILE_URI}}},
    {"text": "hi", "fileData": None},
])
def test_run_file_uri_check_accepts_inline_data(client, part):
    """Past the check, ADK answers for the session that does not exist: no model is called."""
    r = client.post("/run", json=_run_body("new_message", part))
    assert (r.status_code, "inlineData" in r.text) == (404, False), r.text


@pytest.mark.parametrize("message", ["hi", {"parts": 1}, {"parts": ["hi"]}, {"parts": [{"functionResponse": "hi"}]}])
def test_run_file_uri_check_leaves_a_wrong_shape_to_adk(client, message):
    r = client.post("/run", json={"app_name": "dak_agent", "user_id": "u", "session_id": "s", "new_message": message})
    assert r.status_code == 422
