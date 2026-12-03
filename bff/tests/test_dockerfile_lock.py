"""The bff image installs dependencies only as the committed bff/uv.lock says."""
from pathlib import Path

BFF_DIR = Path(__file__).resolve().parent.parent


def test_bff_dockerfile_syncs_locked():
    text = (BFF_DIR / "Dockerfile").read_text().replace("\\\n", " ")
    syncs = [line for line in text.splitlines() if "uv sync" in line]
    assert syncs
    for line in syncs:
        assert "--locked" in line.split(), line
