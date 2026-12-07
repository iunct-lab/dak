"""The Events extension `io.modelcontextprotocol/events` (SEP-3415): `events/list` and `events/poll`.

With MCP_EXPERIMENTAL_EVENTS=true, `create_app()` advertises the extension and serves
`workspace.file_changed` (poll only). Each test sends real JSON-RPC requests to `create_app()`
(2026-07-28, `Mcp-Method` header, the way tests/integration/test_mcp_modern_client.py does)."""
import asyncio
import contextlib
import os
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import httpx2

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import main
from sandbox import SandboxManager
from test_tools import _fake_docker

MODERN = "2026-07-28"
EVENTS = "io.modelcontextprotocol/events"
NAME = "workspace.file_changed"
META = {
    "io.modelcontextprotocol/protocolVersion": MODERN,
    "io.modelcontextprotocol/clientInfo": {"name": "dak-test", "version": "0"},
    "io.modelcontextprotocol/clientCapabilities": {},
}


@contextlib.asynccontextmanager
async def _server(events: bool = True, session: str = "s1"):
    """A `rpc(method, params)` coroutine for a fresh `create_app()` (events on or off), as `session`."""
    env = dict(os.environ)
    env.pop("MCP_EXPERIMENTAL_EVENTS", None)
    if events:
        env["MCP_EXPERIMENTAL_EVENTS"] = "true"
    with patch.dict(os.environ, env, clear=True):
        app = main.create_app()
    http = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://localhost:8001")

    async def rpc(method: str, params: dict | None = None, session_key: str = session) -> dict:
        resp = await http.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": {**(params or {}), "_meta": META}},
            headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                     "Mcp-Protocol-Version": MODERN, "Mcp-Method": method, "X-DAK-Session-Key": session_key},
        )
        return resp.json()

    async with app.router.lifespan_context(app), http:
        yield rpc


def _write(root: str, rel: str, mtime_ns: int | None = None) -> int:
    """Write a file under root; its mtime is set explicitly (later than any cursor taken before this call)."""
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write("x")
    mtime_ns = time.time_ns() + 1_000_000 if mtime_ns is None else mtime_ns
    os.utime(path, ns=(mtime_ns, mtime_ns))
    return mtime_ns


def _paths(result: dict) -> list[str]:
    return [e["data"]["path"] for e in result["events"]]


class EventsTestCase(unittest.TestCase):
    def setUp(self):
        self.sandbox = SandboxManager(mode="inproc")
        patcher = patch.object(main, "_sandbox", self.sandbox)
        patcher.start()
        self.addCleanup(patcher.stop)
        # An app's shutdown destroys every session workspace; these tests poll across several apps.
        self.sandbox.destroy_all = lambda: None
        self.addCleanup(lambda: SandboxManager.destroy_all(self.sandbox))

    def workdir(self, session: str = "s1") -> str:
        return self.sandbox.ensure_session(session)["workdir"]


class TestList(EventsTestCase):
    def test_events_off_by_default(self):
        async def run():
            async with _server(events=False) as rpc:
                return await rpc("server/discover"), await rpc("events/list"), await rpc("events/poll", {"name": NAME})

        discover, listed, polled = asyncio.run(run())
        self.assertNotIn(EVENTS, discover["result"]["capabilities"].get("extensions", {}))
        self.assertEqual(listed["error"]["code"], -32601)
        self.assertEqual(polled["error"]["code"], -32601)

    def test_events_list(self):
        async def run():
            async with _server() as rpc:
                return await rpc("server/discover"), await rpc("events/list")

        discover, listed = asyncio.run(run())
        self.assertEqual(discover["result"]["capabilities"]["extensions"][EVENTS], {})
        events = listed["result"]["events"]
        self.assertEqual([e["name"] for e in events], [NAME])
        self.assertEqual(events[0]["delivery"], ["poll"])
        self.assertEqual(events[0]["inputSchema"]["type"], "object")
        self.assertEqual(sorted(events[0]["payloadSchema"]["properties"]), ["mtime", "path"])

    def test_events_not_listed_in_docker_mode(self):
        async def run():
            async with _server() as rpc:
                return await rpc("events/list"), await rpc("events/poll", {"name": NAME, "cursor": None})

        with tempfile.TemporaryDirectory() as root, \
                patch.object(main, "_sandbox", SandboxManager(mode="docker", run=_fake_docker(root))):
            listed, polled = asyncio.run(run())
        self.assertEqual(listed["result"]["events"], [])
        self.assertEqual(polled["error"]["code"], -32023)


class TestPoll(EventsTestCase):
    def _poll(self, params: dict, session: str = "s1") -> dict:
        async def run():
            async with _server(session=session) as rpc:
                return await rpc("events/poll", {"name": NAME, **params})

        return asyncio.run(run())

    def test_poll_null_cursor_starts(self):
        _write(self.workdir(), "old.txt", 1)
        result = self._poll({"cursor": None})["result"]
        self.assertEqual(result["events"], [])
        self.assertIsInstance(result["cursor"], str)
        self.assertEqual((result["truncated"], result["hasMore"], result["nextPollMs"]), (False, False, 5000))
        self.assertEqual(self._poll({})["result"]["events"], [])  # an absent cursor is null

    def test_poll_returns_written_file(self):
        start = self._poll({"cursor": None})["result"]["cursor"]
        mtime = _write(self.workdir(), "sub/new.txt")
        result = self._poll({"cursor": start})["result"]
        self.assertEqual(_paths(result), ["sub/new.txt"])
        event = result["events"][0]
        self.assertEqual(event["name"], NAME)
        self.assertEqual(event["data"]["mtime"], mtime / 1e9)
        self.assertTrue(event["eventId"] and event["timestamp"].endswith("Z"))

    def test_poll_start_tolerates_coarse_mtime(self):
        # The kernel stamps mtime from a coarse clock that can lag time.time_ns() by a tick,
        # so a file written right after the first poll may carry an mtime just before it.
        start = self._poll({"cursor": None})["result"]["cursor"]
        _write(self.workdir(), "lagging.txt", time.time_ns() - 50_000_000)
        self.assertEqual(_paths(self._poll({"cursor": start})["result"]), ["lagging.txt"])

    def test_poll_cursor_advances(self):
        async def run():
            async with _server() as rpc:
                start = (await rpc("events/poll", {"name": NAME, "cursor": None}))["result"]["cursor"]
                _write(self.workdir(), "a.txt")
                first = (await rpc("events/poll", {"name": NAME, "cursor": start}))["result"]
                again = (await rpc("events/poll", {"name": NAME, "cursor": first["cursor"]}))["result"]
                _write(self.workdir(), "b.txt", time.time_ns() + 2_000_000)
                third = (await rpc("events/poll", {"name": NAME, "cursor": again["cursor"]}))["result"]
                return first, again, third

        first, again, third = asyncio.run(run())
        self.assertEqual(_paths(first), ["a.txt"])
        self.assertEqual(again["events"], [])
        self.assertEqual(again["cursor"], first["cursor"])
        self.assertEqual(_paths(third), ["b.txt"])

    def test_poll_max_events_has_more(self):
        start = self._poll({"cursor": None})["result"]["cursor"]
        base = time.time_ns() + 1_000_000
        for i in range(3):
            _write(self.workdir(), f"f{i}.txt", base + i * 1_000_000)
        first = self._poll({"cursor": start, "maxEvents": 2})["result"]
        self.assertEqual((_paths(first), first["hasMore"]), (["f0.txt", "f1.txt"], True))
        rest = self._poll({"cursor": first["cursor"], "maxEvents": 2})["result"]
        self.assertEqual((_paths(rest), rest["hasMore"]), (["f2.txt"], False))

    def test_poll_same_mtime_files_are_all_returned_once(self):
        start = self._poll({"cursor": None})["result"]["cursor"]
        same = time.time_ns() + 1_000_000
        for name in ("c.txt", "a.txt", "b.txt"):
            _write(self.workdir(), name, same)
        first = self._poll({"cursor": start, "maxEvents": 2})["result"]
        rest = self._poll({"cursor": first["cursor"]})["result"]
        self.assertEqual(_paths(first) + _paths(rest), ["a.txt", "b.txt", "c.txt"])

    def test_poll_stateless_across_apps(self):
        start = self._poll({"cursor": None})["result"]["cursor"]  # one app
        _write(self.workdir(), "x.txt")
        self.assertEqual(_paths(self._poll({"cursor": start})["result"]), ["x.txt"])  # another app

    def test_poll_session_isolation(self):
        start = self._poll({"cursor": None}, session="s2")["result"]["cursor"]
        _write(self.workdir("s1"), "secret.txt")
        _write(self.workdir("s2"), "mine.txt")
        self.assertNotEqual(self.workdir("s1"), self.workdir("s2"))
        self.assertEqual(_paths(self._poll({"cursor": start}, session="s2")["result"]), ["mine.txt"])

    def test_poll_ignores_symlinks(self):
        start = self._poll({"cursor": None})["result"]["cursor"]
        os.symlink("/etc/hostname", os.path.join(self.workdir(), "link"))
        self.assertEqual(self._poll({"cursor": start})["result"]["events"], [])

    def test_poll_errors(self):
        for params, code in (
            ({"name": "nope", "cursor": None}, -32023),
            ({"cursor": "not-a-cursor"}, -32602),
            ({"cursor": None, "maxEvents": 0}, -32602),
            ({"cursor": None, "arguments": {"x": 1}}, -32602),
        ):
            with self.subTest(params=params):
                async def run():
                    async with _server() as rpc:
                        return await rpc("events/poll", {"name": NAME, **params})

                self.assertEqual(asyncio.run(run())["error"]["code"], code)


if __name__ == "__main__":
    unittest.main()
