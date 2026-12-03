"""Every component pins uv's `exclude-newer = "7 days"` and a `required-version` its Dockerfiles satisfy
(run: `uv run --no-project --with pytest pytest scripts -q`)."""
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMPONENTS = ("agent", "mcp-server", "bff", "cli", "maintenance", "tests/integration")
UV_COPY = re.compile(r"COPY\s+--from=ghcr\.io/astral-sh/uv:(\d+(?:\.\d+)*)\b")


def _toml(path: Path) -> dict:
    with path.open("rb") as f:
        return tomllib.load(f)


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(p) for p in text.split("."))


def _required_floor(component: str) -> tuple[int, ...]:
    spec = _toml(ROOT / component / "pyproject.toml")["tool"]["uv"]["required-version"]
    match = re.fullmatch(r">=\s*(\d+(?:\.\d+)*)", spec)
    assert match, f"{component}: required-version {spec!r} is not a '>=X.Y.Z' floor"
    return _version(match.group(1))


def test_pyproject_has_exclude_newer():
    for component in COMPONENTS:
        uv = _toml(ROOT / component / "pyproject.toml").get("tool", {}).get("uv", {})
        assert uv.get("exclude-newer") == "7 days", f"{component}: tool.uv.exclude-newer"
        assert uv.get("required-version") == ">=0.13.4", f"{component}: tool.uv.required-version"


def test_lock_has_relative_span_only():
    for component in COMPONENTS:
        options = _toml(ROOT / component / "uv.lock").get("options", {})
        assert options.get("exclude-newer-span") == "P7D", f"{component}: options.exclude-newer-span"
        assert options.get("exclude-newer", "0001-01-01T00:00:00Z") == "0001-01-01T00:00:00Z", (
            f"{component}: the lock holds an absolute exclude-newer date"
        )


def test_dockerfile_uv_meets_required_version():
    checked = 0
    for component in COMPONENTS:
        floor = _required_floor(component)
        for dockerfile in sorted((ROOT / component).glob("Dockerfile*")):
            for line in dockerfile.read_text(encoding="utf-8").splitlines():
                if "astral-sh/uv" not in line:
                    continue
                match = UV_COPY.search(line)
                # a tag this test cannot read (latest, a digest, a build argument) must not pass unchecked
                assert match, f"{dockerfile.relative_to(ROOT)}: cannot read the uv version in {line.strip()!r}"
                checked += 1
                assert _version(match.group(1)) >= floor, (
                    f"{dockerfile.relative_to(ROOT)}: uv {match.group(1)} is older than required-version >={'.'.join(map(str, floor))}"
                )
    assert checked, "no Dockerfile copies uv from ghcr.io/astral-sh/uv"
