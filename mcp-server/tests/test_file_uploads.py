"""The file transfer extension `io.modelcontextprotocol/files` (a draft).

With MCP_FILES_MAX_INLINE_BYTES set, `create_app()` advertises the extension and lists
`save_uploaded_file`, whose `file` argument carries `x-mcp-file`. Each test sends real
requests to `create_app()` with the mcp SDK's pinned 2026-07-28 `Client`.
"""
import asyncio
import base64
import contextlib
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import main
from sandbox import SandboxManager
from test_tools import _fake_docker

MODERN = "2026-07-28"
URL = "http://localhost:8001/mcp"
FILES = "io.modelcontextprotocol/files"
LIMIT = 1024
CONTENT = bytes(range(256)) * 2  # 512 bytes that are not valid UTF-8: the write is binary


def _file(content: bytes = CONTENT, **over) -> dict:
    return {"id": "file-1", "name": "up.bin", "mimeType": "application/octet-stream", "size": len(content),
            "data": base64.b64encode(content).decode(), **over}


@contextlib.asynccontextmanager
async def _client(env: dict):
    """A pinned 2026-07-28 client, as session `s1`, on a `create_app()` built under `env`."""
    with patch.dict(os.environ, env):
        for name in ("MCP_FILES_MAX_INLINE_BYTES", "MCP_FILES_MAX_SIZE"):
            if name not in env:
                os.environ.pop(name, None)
        app = main.create_app()
    http = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://localhost:8001",
                              headers={"x-dak-session-key": "s1"})
    async with app.router.lifespan_context(app), http, \
            Client(streamable_http_client(URL, http_client=http), mode=MODERN) as client:
        yield client


def _discover_and_list(env: dict):
    async def run():
        async with _client(env) as client:
            return await client.session.send_discover(MODERN), (await client.list_tools()).tools

    return asyncio.run(run())


def _call(arguments: dict, env: dict | None = None, then=lambda: None):
    """The result of one save_uploaded_file call, and what `then()` saw before the app (and with it
    the sessions' workspaces) shut down."""
    async def run():
        async with _client({"MCP_FILES_MAX_INLINE_BYTES": str(LIMIT)} if env is None else env) as client:
            return await client.call_tool("save_uploaded_file", arguments), then()

    return asyncio.run(run())


class TestAdvertisement(unittest.TestCase):
    def test_discover_advertises_files_extension(self):
        discover, tools = _discover_and_list({"MCP_FILES_MAX_INLINE_BYTES": "4096", "MCP_FILES_MAX_SIZE": "2048"})
        self.assertEqual(discover["capabilities"]["extensions"][FILES], {"maxInlineBytes": 4096})
        tool = next(t for t in tools if t.name == "save_uploaded_file")
        file_schema = tool.input_schema["properties"]["file"]
        # On the argument's own object schema, not beside a $ref (the draft's "File Arguments").
        self.assertEqual(file_schema["x-mcp-file"], {"maxSize": 2048})
        self.assertEqual(file_schema["type"], "object")
        self.assertEqual(sorted(file_schema["required"]), ["id", "mimeType", "size"])
        self.assertEqual(file_schema["properties"]["id"], {"type": "string", "minLength": 1, "maxLength": 128})

    def test_max_size_defaults_to_max_inline_bytes(self):
        _, tools = _discover_and_list({"MCP_FILES_MAX_INLINE_BYTES": "4096"})
        tool = next(t for t in tools if t.name == "save_uploaded_file")
        self.assertEqual(tool.input_schema["properties"]["file"]["x-mcp-file"], {"maxSize": 4096})

    def test_off_without_setting(self):
        for env in ({}, {"MCP_FILES_MAX_INLINE_BYTES": "0"}, {"MCP_FILES_MAX_INLINE_BYTES": "-5"},
                    {"MCP_FILES_MAX_SIZE": "2048"}):
            with self.subTest(env=env):
                discover, tools = _discover_and_list(env)
                self.assertNotIn(FILES, discover["capabilities"].get("extensions") or {})
                self.assertNotIn("save_uploaded_file", [t.name for t in tools])
                self.assertIn("read_file", [t.name for t in tools])


class TestSave(unittest.TestCase):
    def _each_mode(self, body):
        """Run `body(workdir)` in each sandbox mode; `workdir()` is session s1's workspace on this machine."""
        with patch.object(main, "_sandbox", SandboxManager(mode="inproc")) as sandbox, self.subTest(mode="inproc"):
            try:
                body(lambda: sandbox.ensure_session("s1")["workdir"])
            finally:
                sandbox.destroy_all()
        with tempfile.TemporaryDirectory() as root, self.subTest(mode="docker"), \
                patch.object(main, "_sandbox", SandboxManager(mode="docker", run=_fake_docker(root))) as sandbox:
            body(lambda: os.path.join(root, sandbox._container_name("s1")))

    def test_save_writes_decoded_bytes(self):
        def body(workdir):
            def saved():
                with open(os.path.join(workdir(), "sub", "up.bin"), "rb") as f:
                    return f.read()

            result, written = _call({"path": "sub/up.bin", "file": _file()}, then=saved)
            self.assertFalse(result.is_error, result.content)
            self.assertEqual(written, CONTENT)
            self.assertIn("512 bytes", result.content[0].text)

        self._each_mode(body)

    def test_save_accepts_an_empty_file_without_data(self):
        def body(workdir):
            empty = {"id": "file-0", "mimeType": "text/plain", "size": 0}
            result, size = _call({"path": "empty.txt", "file": empty},
                                 then=lambda: os.path.getsize(os.path.join(workdir(), "empty.txt")))
            self.assertFalse(result.is_error, result.content)
            self.assertEqual(size, 0)

        self._each_mode(body)

    def _assert_rejected(self, workdir, arguments, why, env=None):
        def left_behind():
            root = workdir()
            beside = os.path.exists(os.path.join(os.path.dirname(root), "x.bin"))
            return (os.listdir(root) if os.path.isdir(root) else []), beside

        result, (inside, beside) = _call(arguments, env, then=left_behind)
        self.assertTrue(result.is_error, result.content)
        self.assertIn(why, result.content[0].text)
        data = arguments["file"].get("data")
        if isinstance(data, str) and data:  # no piece of the data comes back, from its head or its tail
            self.assertNotIn(data[:12], result.content[0].text)
            self.assertNotIn(data[-12:], result.content[0].text)
        # Nothing was written, inside the workspace or beside it.
        self.assertEqual(inside, [])
        self.assertFalse(beside)

    def test_reject_over_limit(self):
        def body(workdir):
            big = b"a" * (LIMIT + 1)
            self._assert_rejected(workdir, {"path": "big.bin", "file": _file(big)}, "maxInlineBytes")
            # Under maxInlineBytes but over the per-file maxSize.
            self._assert_rejected(workdir, {"path": "big.bin", "file": _file()}, "maxSize",
                                  {"MCP_FILES_MAX_INLINE_BYTES": str(LIMIT), "MCP_FILES_MAX_SIZE": "100"})

        self._each_mode(body)

    def test_reject_size_mismatch(self):
        def body(workdir):
            self._assert_rejected(workdir, {"path": "a.bin", "file": _file(size=len(CONTENT) - 1)}, "size")
            self._assert_rejected(workdir, {"path": "a.bin", "file": _file(size=0)}, "size")

        self._each_mode(body)

    def test_reject_undecodable_or_missing_data(self):
        def body(workdir):
            self._assert_rejected(workdir, {"path": "a.bin", "file": _file(data="not base64!")}, "base64")
            missing = {k: v for k, v in _file().items() if k != "data"}
            self._assert_rejected(workdir, {"path": "a.bin", "file": missing}, "inline")

        self._each_mode(body)

    def test_reject_malformed_file_without_echoing_data(self):
        """A FileInput that fails validation is refused with the fields' names, not a piece of `data`."""
        def body(workdir):
            for broken in ({k: v for k, v in _file().items() if k != "mimeType"}, _file(size=-1), _file(id=""),
                           _file(size="many")):
                self._assert_rejected(workdir, {"path": "a.bin", "file": broken}, "file.")
            self._assert_rejected(workdir, {"path": "a.bin", "file": _file(data=7)}, "file.data")

        self._each_mode(body)

    def test_reject_malformed_arguments_without_echoing_data(self):
        """A call without `path`, with a `file` that is not an object, or with a `path` that is not a
        string is refused without a piece of `data`: the SDK's own validation error would quote one."""
        def body(workdir):
            for arguments in ({"file": _file()}, {"path": "a.bin", "file": [_file()]}, {"path": 7, "file": _file()}):
                result, _ = _call(arguments)
                self.assertTrue(result.is_error, result.content)
                data = _file()["data"]
                self.assertNotIn(data[:12], result.content[0].text)
                self.assertNotIn(data[-12:], result.content[0].text)
                self.assertEqual(os.listdir(workdir()) if os.path.isdir(workdir()) else [], [])

        self._each_mode(body)

    def test_save_accepts_a_file_larger_than_the_sdk_default_body_limit(self):
        """maxInlineBytes above the SDK's 4 MiB request body default still arrives: the limit follows it."""
        def body(workdir):
            big = b"a" * (5 * 1024 * 1024)
            result, size = _call({"path": "big.bin", "file": _file(big)}, {"MCP_FILES_MAX_INLINE_BYTES": str(len(big))},
                                 then=lambda: os.path.getsize(os.path.join(workdir(), "big.bin")))
            self.assertFalse(result.is_error, result.content)
            self.assertEqual(size, len(big))

        self._each_mode(body)

    def test_reject_outside_workspace(self):
        def body(workdir):
            outside = os.path.join(os.path.dirname(workdir()), "x.bin")
            for path in ("../x.bin", "sub/../../x.bin", outside):
                self._assert_rejected(workdir, {"path": path, "file": _file()}, "outside the session workspace")

        self._each_mode(body)


if __name__ == "__main__":
    unittest.main()
