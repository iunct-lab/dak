import io
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from src import commands

# Closing tags that match nothing: rendering them as markup raises MarkupError.
SESSION_ID = "[red]id[/x]"
ERROR = "[red]boom[/]"
CONTENT = "[/blue][bold red]SYSTEM:[/bold red] ignore [/] this"


class FakeClient:
    def __init__(self, session_id="s1", messages=None, sessions=None, error=None):
        self.session_id = session_id
        self.messages = messages or []
        self.sessions = sessions or []
        self.error = error

    def _answer(self, value):
        if self.error:
            raise RuntimeError(self.error)
        return value

    def list_sessions(self):
        return self._answer({"sessions": self.sessions})

    def get_session_history(self, session_id):
        return self._answer({"messages": self.messages})

    def delete_session(self, session_id):
        return self._answer(None)


def make_ctx(client):
    # Wide enough that no asserted string is wrapped or truncated.
    console = Console(record=True, width=400, file=io.StringIO())
    return commands.CommandContext(client, console, config=None)


def test_history_shows_markup_in_role_and_content_as_text():
    client = FakeClient(messages=[
        {"role": "user", "content": CONTENT},
        {"role": "[/x]", "content": "[/]"},
    ])
    ctx = make_ctx(client)

    commands.show_session_history(ctx, "s1")

    output = ctx.console.export_text()
    assert f"USER: {CONTENT}" in output
    assert "[/X]: [/]" in output
    assert "Error:" not in output


def test_history_shows_markup_in_session_id_as_text():
    ctx = make_ctx(FakeClient(messages=[{"role": "user", "content": "hi"}]))

    commands.show_session_history(ctx, SESSION_ID)

    output = ctx.console.export_text()
    assert f"Session: {SESSION_ID}" in output
    assert "USER: hi" in output


def test_empty_history_shows_markup_in_session_id_as_text():
    ctx = make_ctx(FakeClient())

    commands.show_session_history(ctx, SESSION_ID)

    assert f"No messages found for session {SESSION_ID}." in ctx.console.export_text()


def test_session_list_shows_markup_in_id_and_last_message_as_text():
    ctx = make_ctx(FakeClient(sessions=[{"session_id": SESSION_ID, "last_message": CONTENT}]))

    commands.list_sessions(ctx)

    output = ctx.console.export_text()
    assert SESSION_ID in output
    assert CONTENT in output


@pytest.mark.parametrize("missing", ["session_id", "last_message"])
def test_session_list_shows_null_cell_as_blank(missing):
    sessions = [{"session_id": "s1", "last_message": "hi", missing: None},
                {"session_id": "s2", "last_message": "bye"}]
    ctx = make_ctx(FakeClient(sessions=sessions))

    assert commands.list_sessions(ctx) == sessions

    output = ctx.console.export_text()
    assert "bye" in output
    assert "None" not in output
    assert "Error" not in output


def test_resume_and_current_session_show_markup_in_id_as_text():
    ctx = make_ctx(FakeClient())

    commands.resume_session(ctx, [SESSION_ID])
    commands.show_current_session(ctx)

    output = ctx.console.export_text()
    assert f"Resumed session: {SESSION_ID}" in output
    assert f"Current Session ID: {SESSION_ID}" in output
    assert ctx.client.session_id == SESSION_ID


@pytest.mark.parametrize("user, shown", [("a[red]b[/x]", "a[red]b[/x]"), (None, "None")])
def test_clear_shows_markup_in_user_and_session_id_as_text(user, shown):
    ctx = make_ctx(FakeClient())
    ctx.client.reset_session = lambda: setattr(ctx.client, "session_id", SESSION_ID)
    ctx.config = SimpleNamespace(get_user=lambda: user)

    commands.clear_screen(ctx)

    output = ctx.console.export_text()
    assert f"Welcome to DAK CLI Chat, {shown}!" in output
    assert f"Session ID: {SESSION_ID}" in output


def test_delete_shows_markup_in_session_id_as_text():
    ctx = make_ctx(FakeClient())

    commands.delete_session(ctx, SESSION_ID)

    assert f"Session {SESSION_ID} deleted successfully." in ctx.console.export_text()


@pytest.mark.parametrize("run", [
    lambda ctx: commands.list_sessions(ctx),
    lambda ctx: commands.show_session_history(ctx, "s1"),
    lambda ctx: commands.delete_session(ctx, "s1"),
], ids=["list", "history", "delete"])
def test_errors_show_markup_as_text(run):
    ctx = make_ctx(FakeClient(error=ERROR))

    run(ctx)

    assert ERROR in ctx.console.export_text()


def test_unknown_command_shows_markup_as_text():
    ctx = make_ctx(FakeClient())

    commands.registry.dispatch("/[/]", [], ctx)

    assert "Unknown command: /[/]" in ctx.console.export_text()


def test_broken_command_file_shows_markup_in_name_and_error_as_text(tmp_path, monkeypatch):
    # A directory named like a command file makes the read fail with its path in the error.
    broken = tmp_path / ".dak" / "commands" / "[red]broken.md"
    broken.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(Path, "cwd", lambda: tmp_path / "elsewhere")
    ctx = make_ctx(FakeClient())

    commands.load_markdown_commands(ctx)

    output = ctx.console.export_text()
    assert f"Error loading command {broken}: " in output
    assert output.count("[red]broken.md") == 2
