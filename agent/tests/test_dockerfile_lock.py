"""The agent images install dependencies only as the committed agent/uv.lock says.

compose image (Dockerfile): every `uv sync` has --locked, so a pyproject.toml that
drifts from the lock stops the build instead of being re-resolved.
Lambda image (Dockerfile.lambda): `uv export` keeps the hashes, so pip checks every
distribution against the SHA-256 in the lock (pip turns on hash checking by itself
when a requirements file carries hashes).
"""
from pathlib import Path

AGENT_DIR = Path(__file__).resolve().parent.parent


def _commands(dockerfile: str, prefix: str) -> list[str]:
    """Lines of a Dockerfile (joined across `\\` continuations) that contain `prefix`."""
    text = (AGENT_DIR / dockerfile).read_text().replace("\\\n", " ")
    return [line for line in text.splitlines() if prefix in line]


def test_agent_dockerfile_syncs_locked():
    syncs = _commands("Dockerfile", "uv sync")
    assert len(syncs) == 2
    for line in syncs:
        assert "--locked" in line.split(), line


def test_lambda_dockerfile_keeps_hashes():
    exports = _commands("Dockerfile.lambda", "uv export")
    assert len(exports) == 1
    assert "--no-hashes" not in exports[0]
    assert "--frozen" in exports[0]
