"""run_smoke_suite runs the real-LLM smoke DAK_SMOKE_RUNS times and keeps one JUnit XML per run
(run: `uv run --no-project --with pytest pytest -q scripts/test_smoke_runs.py`)."""
import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# A fake `uv`: log the arguments of every call on one line; exit 1 on the call numbers in FAIL_ON.
FAKE_UV = """#!/bin/sh
echo "$*" >> "$FAKE_UV_LOG"
n=$(wc -l < "$FAKE_UV_LOG")
for f in $FAIL_ON; do [ "$n" = "$f" ] && exit 1; done
exit 0
"""


def _run(tmp_path, runs=None, fail_on="", stale=()):
    # A copy of the repo layout the function needs, so the test never touches real reports
    work = tmp_path / "repo"
    (work / "scripts").mkdir(parents=True)
    (work / "tests/integration").mkdir(parents=True)
    shutil.copy(ROOT / "scripts/smoke_common.sh", work / "scripts/smoke_common.sh")
    for name in stale:
        (work / "tests/integration" / name).write_text("<testsuites/>")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    uv = bindir / "uv"
    uv.write_text(FAKE_UV)
    uv.chmod(0o755)
    log = tmp_path / "uv.log"
    log.touch()
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "FAKE_UV_LOG": str(log), "FAIL_ON": fail_on}
    env.pop("DAK_SMOKE_RUNS", None)
    if runs is not None:
        env["DAK_SMOKE_RUNS"] = str(runs)
    proc = subprocess.run(
        ["bash", "-c", "set -euo pipefail; source scripts/smoke_common.sh; run_smoke_suite"],
        cwd=work, env=env, capture_output=True, text=True,
    )
    return proc, log.read_text().splitlines(), sorted(p.name for p in (work / "tests/integration").iterdir())


def _reports(calls):
    return [next(a for a in c.split() if a.startswith("--junitxml=")) for c in calls]


def test_three_runs_write_three_reports(tmp_path):
    proc, calls, _ = _run(tmp_path, runs=3)
    assert proc.returncode == 0, proc.stderr
    assert len(calls) == 3
    assert all(c.startswith("run pytest test_smoke_real_llm.py") for c in calls)
    assert _reports(calls) == [f"--junitxml=eval-report-{i}.xml" for i in (1, 2, 3)]


def test_default_is_one_run(tmp_path):
    proc, calls, _ = _run(tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert _reports(calls) == ["--junitxml=eval-report-1.xml"]


def test_a_failed_run_does_not_stop_the_rest(tmp_path):
    proc, calls, _ = _run(tmp_path, runs=3, fail_on="2")
    assert len(calls) == 3
    assert proc.returncode != 0



def test_reports_from_an_earlier_run_are_removed(tmp_path):
    proc, calls, left = _run(tmp_path, runs=1, stale=("eval-report-2.xml", "eval-report-3.xml", "other.xml"))
    assert proc.returncode == 0, proc.stderr
    assert left == ["other.xml"]
