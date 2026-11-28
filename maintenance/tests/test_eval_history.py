import datetime
import json

import pytest

from dak_maintenance.cli import main
from dak_maintenance.eval_history import (
    check_budget, context_metrics, count_runs, make_record, summarize_junit, summarize_runs,
)

JUNIT = """<?xml version="1.0" encoding="utf-8"?><testsuites name="pytest tests">
<testsuite name="pytest" errors="0" failures="1" skipped="0" tests="4">
<testcase name="a" /><testcase name="b" /><testcase name="c" /><testcase name="d"><failure /></testcase>
</testsuite></testsuites>"""

# 実 LLM スモークの長い調査のテストが record_property で残す指標（2 件あれば和）
JUNIT_CONTEXT = """<?xml version="1.0" encoding="utf-8"?><testsuites name="pytest tests">
<testsuite name="pytest" errors="0" failures="0" skipped="0" tests="2">
<testcase name="a"><properties><property name="context_model_calls" value="6" />
<property name="context_overflow_calls" value="1" /><property name="context_overflow_rate" value="0.167" />
<property name="context_compactions" value="2" /><property name="context_total_tokens" value="9000" />
<property name="other" value="x" /><property name="total_tokens" value="5" /></properties></testcase>
<testcase name="b"><properties><property name="context_model_calls" value="2" />
<property name="context_total_tokens" value="1000" /></properties></testcase>
</testsuite></testsuites>"""


def _history(tmp_path, rows):
    path = tmp_path / "history.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def test_record_from_junit_keeps_old_keys_and_adds_provider(tmp_path):
    junit = tmp_path / "eval-report.xml"
    junit.write_text(JUNIT, encoding="utf-8")
    rec = make_record(summarize_junit(str(junit)), model="llama3.1:8b", provider="ollama",
                      runner="github-hosted", profile="", small_model="",
                      today=datetime.date(2026, 10, 2))
    assert rec == {
        "date": "2026-10-02", "model": "llama3.1:8b", "total": 4, "passed": 3, "failed": 1,
        "skipped": 0, "pass_rate": 0.75, "provider": "ollama", "runner": "github-hosted", "profile": "",
        "small_model": "", "vulnerabilities": {}, "context": {}, "args_judge_model": "",
    }
    assert list(rec)[:7] == ["date", "model", "total", "passed", "failed", "skipped", "pass_rate"]


def test_missing_junit_is_zero_tests(tmp_path):
    assert summarize_junit(str(tmp_path / "none.xml")) == {
        "total": 0, "passed": 0, "failed": 0, "skipped": 0, "pass_rate": 0.0,
    }


def test_count_treats_rows_without_provider_as_ollama_and_skips_other_months(tmp_path):
    path = _history(tmp_path, [
        {"date": "2026-09-30", "model": "llama3.1:8b"},                       # 前の月
        {"date": "2026-10-01", "model": "llama3.1:8b"},                       # provider なし = ollama
        {"date": "2026-10-02", "model": "x", "provider": "bedrock"},
        {"date": "2026-10-03", "model": "x", "provider": "bedrock"},
        {"date": "2026-11-01", "model": "x", "provider": "bedrock"},          # 次の月
    ])
    assert count_runs(str(path), provider="ollama", year_month="2026-10") == 1
    assert count_runs(str(path), provider="bedrock", year_month="2026-10") == 2
    assert count_runs(str(tmp_path / "none.jsonl"), provider="bedrock", year_month="2026-10") == 0


def test_budget_denies_at_the_limit():
    assert check_budget(3, 4, provider="bedrock")[0] is True
    allowed, reason = check_budget(4, 4, provider="bedrock")
    assert allowed is False
    assert reason == "今月の bedrock の実行は 4 回で、上限 4 回に達した"


def test_budget_cli_writes_allowed_false_and_reason(tmp_path, monkeypatch):
    month = datetime.date.today().strftime("%Y-%m")
    path = _history(tmp_path, [{"date": f"{month}-01", "model": "x", "provider": "bedrock"}])
    out, summary = tmp_path / "out", tmp_path / "summary"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert main(["eval-budget", "--history", str(path), "--provider", "bedrock", "--limit", "1"]) == 0
    assert "allowed=false\n" in out.read_text()
    assert "reason=今月の bedrock の実行は 1 回で、上限 1 回に達した\n" in out.read_text()
    assert "上限 1 回に達した" in summary.read_text()


def test_record_cli_appends_one_line(tmp_path, monkeypatch):
    junit = tmp_path / "eval-report.xml"
    junit.write_text(JUNIT, encoding="utf-8")
    path = _history(tmp_path, [{"date": "2026-09-24", "model": "llama3.1:8b", "pass_rate": 0.75}])
    out, summary = tmp_path / "out", tmp_path / "summary"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert main(["eval-record", "--junit", str(junit), "--history", str(path),
                 "--model", "bedrock/us.openai.gpt-5.6-luna", "--provider", "bedrock"]) == 0
    lines = path.read_text().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[1])["provider"] == "bedrock"
    assert json.loads(lines[1])["runner"] == "github-hosted"
    assert json.loads(lines[1])["profile"] == ""
    assert json.loads(lines[1])["small_model"] == ""
    assert out.read_text() == "pass_rate=0.75\n"
    assert summary.read_text() == "### Nightly eval (bedrock/us.openai.gpt-5.6-luna)\n\n- pass_rate: **0.75** (3/4, skipped 0, runs 1)\n"


def test_record_cli_writes_the_profile(tmp_path, monkeypatch):
    # プロファイルあり/なしの行を見比べるために、DAK_HARNESS_PROFILE に渡した名前を行に残す
    junit = tmp_path / "eval-report.xml"
    junit.write_text(JUNIT, encoding="utf-8")
    path = tmp_path / "history.jsonl"
    summary = tmp_path / "summary"
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert main(["eval-record", "--junit", str(junit), "--history", str(path),
                 "--model", "llama3.1:8b", "--profile", "qwen-small"]) == 0
    assert json.loads(path.read_text())["profile"] == "qwen-small"
    assert summary.read_text().startswith("### Nightly eval (llama3.1:8b, profile qwen-small)\n")


def test_record_cli_writes_the_small_model(tmp_path, monkeypatch):
    # Meta-Agent のモデルあり/なしの行を見比べるために、DAK_SMALL_MODEL に渡したモデルを行に残す
    junit = tmp_path / "eval-report.xml"
    junit.write_text(JUNIT, encoding="utf-8")
    path = tmp_path / "history.jsonl"
    summary = tmp_path / "summary"
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert main(["eval-record", "--junit", str(junit), "--history", str(path),
                 "--model", "llama3.1:8b", "--small-model", "qwen3:1.7b"]) == 0
    assert json.loads(path.read_text())["small_model"] == "qwen3:1.7b"
    assert summary.read_text().startswith("### Nightly eval (llama3.1:8b, small_model qwen3:1.7b)\n")


def test_record_cli_heading_puts_the_small_model_after_the_profile(tmp_path, monkeypatch):
    summary = tmp_path / "summary"
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert main(["eval-record", "--junit", str(tmp_path / "none.xml"), "--history", str(tmp_path / "h.jsonl"),
                 "--model", "llama3.1:8b", "--profile", "qwen-small", "--small-model", "qwen3:1.7b"]) == 0
    assert summary.read_text().startswith("### Nightly eval (llama3.1:8b, profile qwen-small, small_model qwen3:1.7b)\n")


def test_context_metrics_sum_the_properties_and_recompute_the_rate(tmp_path):
    junit = tmp_path / "eval-report.xml"
    junit.write_text(JUNIT_CONTEXT, encoding="utf-8")
    assert context_metrics(str(junit)) == {
        "model_calls": 8, "overflow_calls": 1, "compactions": 2, "total_tokens": 10000, "overflow_rate": 0.125,
    }


def test_context_metrics_read_suite_properties(tmp_path):
    # record_testsuite_property（xunit2 のスイート）は testsuite の直下に書く
    junit = tmp_path / "eval-report.xml"
    junit.write_text("""<?xml version="1.0" encoding="utf-8"?><testsuites name="pytest tests">
<testsuite name="pytest" errors="0" failures="0" skipped="0" tests="1"><properties>
<property name="context_model_calls" value="10" /><property name="context_overflow_calls" value="0" />
<property name="context_compactions" value="0" /><property name="context_total_tokens" value="25964" />
</properties><testcase name="a" /></testsuite></testsuites>""", encoding="utf-8")
    assert context_metrics(str(junit)) == {
        "model_calls": 10, "overflow_calls": 0, "compactions": 0, "total_tokens": 25964, "overflow_rate": 0.0,
    }


def test_context_metrics_ignore_properties_without_the_prefix(tmp_path):
    junit = tmp_path / "eval-report.xml"
    junit.write_text(JUNIT.replace('<testcase name="a" />',
                                   '<testcase name="a"><properties><property name="total_tokens" value="5" />'
                                   '</properties></testcase>'), encoding="utf-8")
    assert context_metrics(str(junit)) == {}


def test_context_metrics_are_empty_without_properties(tmp_path):
    junit = tmp_path / "eval-report.xml"
    junit.write_text(JUNIT, encoding="utf-8")
    assert context_metrics(str(junit)) == {}
    assert context_metrics(str(tmp_path / "none.xml")) == {}


def test_record_cli_writes_the_context_metrics(tmp_path, monkeypatch):
    junit = tmp_path / "eval-report.xml"
    junit.write_text(JUNIT_CONTEXT, encoding="utf-8")
    path = tmp_path / "history.jsonl"
    summary = tmp_path / "summary"
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert main(["eval-record", "--junit", str(junit), "--history", str(path), "--model", "llama3.2:3b"]) == 0
    assert json.loads(path.read_text())["context"]["overflow_rate"] == 0.125
    assert "- context: overflow_rate 0.125 (1/8), compactions 2, total_tokens 10000\n" in summary.read_text()


def _run_xml(results):
    """results: {testcase 名: "pass" | "fail" | "skip"} の JUnit XML（classname は t.X）。"""
    child = {"pass": "", "fail": "<failure />", "skip": "<skipped />"}
    cases = "".join(f'<testcase classname="t.X" name="{n}">{child[r]}</testcase>' for n, r in results.items())
    n = len(results)
    return (f'<?xml version="1.0" encoding="utf-8"?><testsuites><testsuite name="pytest" errors="0" '
            f'failures="{list(results.values()).count("fail")}" skipped="{list(results.values()).count("skip")}" '
            f'tests="{n}">{cases}</testsuite></testsuites>')


def test_record_with_three_runs_has_runs_and_cases(tmp_path):
    runs = [{"a": "pass", "b": "pass"}, {"a": "pass", "b": "fail"}, {"a": "pass", "b": "pass"}]
    paths = []
    for i, r in enumerate(runs):
        p = tmp_path / f"r{i}.xml"
        p.write_text(_run_xml(r), encoding="utf-8")
        paths.append(str(p))
    s = summarize_runs(paths)
    assert s["runs"] == 3
    assert s["cases"] == {"t.X::a": 1.0, "t.X::b": 0.667}
    assert (s["total"], s["passed"], s["failed"], s["skipped"], s["pass_rate"]) == (6, 5, 1, 0, 0.833)


def test_skip_is_not_a_pass_in_cases(tmp_path):
    p1, p2 = tmp_path / "1.xml", tmp_path / "2.xml"
    p1.write_text(_run_xml({"a": "pass"}), encoding="utf-8")
    p2.write_text(_run_xml({"a": "skip"}), encoding="utf-8")
    assert summarize_runs([str(p1), str(p2)])["cases"] == {"t.X::a": 0.5}


def test_runs_count_only_existing_reports_and_a_missing_case_is_not_a_pass(tmp_path):
    p1, p2 = tmp_path / "1.xml", tmp_path / "2.xml"
    p1.write_text(_run_xml({"a": "pass", "b": "pass"}), encoding="utf-8")
    p2.write_text(_run_xml({"a": "pass"}), encoding="utf-8")   # 途中で切れた回: b が無い
    s = summarize_runs([str(p1), str(p2), str(tmp_path / "missing.xml")])
    assert s["runs"] == 2
    assert s["cases"] == {"t.X::a": 1.0, "t.X::b": 0.5}


def test_record_with_one_run_has_runs_1_and_keeps_the_old_fields(tmp_path):
    junit = tmp_path / "eval-report.xml"
    junit.write_text(JUNIT, encoding="utf-8")
    s = summarize_runs([str(junit)])
    assert s["runs"] == 1
    assert {k: v for k, v in s.items() if k not in ("runs", "cases")} == summarize_junit(str(junit))
    rec = make_record(s, model="m", provider="ollama", runner="r", profile="", small_model="",
                      today=datetime.date(2026, 10, 2))
    assert list(rec)[:7] == ["date", "model", "total", "passed", "failed", "skipped", "pass_rate"]
    assert (rec["total"], rec["passed"], rec["failed"], rec["pass_rate"]) == (4, 3, 1, 0.75)


def test_record_has_the_args_judge_model(tmp_path, monkeypatch):
    junit = tmp_path / "eval-report.xml"
    junit.write_text(JUNIT, encoding="utf-8")
    path = tmp_path / "history.jsonl"
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    base = ["eval-record", "--junit", str(junit), "--history", str(path), "--model", "m"]
    assert main(base) == 0
    assert main(base + ["--args-judge-model", "claude-haiku"]) == 0
    first, second = (json.loads(line) for line in path.read_text().splitlines())
    assert first["args_judge_model"] == ""
    assert second["args_judge_model"] == "claude-haiku"


def test_record_cli_takes_many_junit_and_sums_context(tmp_path, monkeypatch, capsys):
    a, b = tmp_path / "a.xml", tmp_path / "b.xml"
    a.write_text(JUNIT_CONTEXT, encoding="utf-8")
    b.write_text(JUNIT_CONTEXT, encoding="utf-8")
    path = tmp_path / "history.jsonl"
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    assert main(["eval-record", "--junit", str(a), "--junit", str(b), "--history", str(path), "--model", "m"]) == 0
    rec = json.loads(path.read_text())
    assert (rec["runs"], rec["total"]) == (2, 4)
    assert rec["context"] == {"model_calls": 16, "overflow_calls": 2, "compactions": 4, "total_tokens": 20000,
                              "overflow_rate": 0.125}
    assert "runs 2" in capsys.readouterr().out


@pytest.mark.parametrize("argv", [
    ["eval-budget", "--provider", "bedrock", "--limit", "4"],
    ["eval-record", "--junit", "x.xml", "--model", "m"],
])
def test_history_path_is_required(argv):
    # 既定の相対パスにすると、maintenance/ から実行したとき別の履歴を数えて上限を素通りする
    with pytest.raises(SystemExit) as exc:
        main(argv)
    assert exc.value.code == 2


def _record_argv(tmp_path, *extra):
    junit = tmp_path / "eval-report.xml"
    junit.write_text(JUNIT, encoding="utf-8")
    history = tmp_path / "history.jsonl"
    return ["eval-record", "--junit", str(junit), "--history", str(history), "--model", "m", *extra], history


def test_record_has_vulnerabilities_per_lock(tmp_path, monkeypatch):
    summary_file = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))
    audit_dir = tmp_path / "audit"
    audit_dir.mkdir()
    vuln = {"id": "GHSA-aaaa", "dependency": {"name": "p", "version": "1.0"}}
    (audit_dir / "agent.json").write_text(json.dumps({"vulnerabilities": [vuln]}))
    (audit_dir / "cli.json").write_text(json.dumps({"vulnerabilities": []}))
    (audit_dir / "bff.json").write_text("not json")
    argv, history = _record_argv(tmp_path, "--audit-dir", str(audit_dir))
    assert main(argv) == 0
    row = json.loads(history.read_text().splitlines()[-1])
    v = row["vulnerabilities"]
    assert v["agent"] == {"ids": ["GHSA-aaaa"], "error": None}
    assert v["cli"] == {"ids": [], "error": None}
    assert v["bff"]["ids"] == [] and v["bff"]["error"]
    assert "vulnerabilities: agent 1, bff error, cli 0" in summary_file.read_text()


def test_record_without_audit_dir_has_empty_vulnerabilities(tmp_path):
    argv, history = _record_argv(tmp_path)
    assert main(argv) == 0
    assert json.loads(history.read_text().splitlines()[-1])["vulnerabilities"] == {}
