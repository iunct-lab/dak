"""nightly-eval の結果の記録（リリース eval-history の asset history.jsonl）と、経路ごとの月の実行回数の上限。

`provider` は経路（ollama / bedrock …）、`runner` は実行環境。`provider` の無い古い行は ollama とみなす。
`profile` は DAK_HARNESS_PROFILE に渡した名前（空なら未指定 = モデル名の pattern で解決）。
`small_model` は DAK_SMALL_MODEL に渡した Meta-Agent のモデル（空なら未指定 = メインのモデル）。
`context` は実 LLM スモークのテストが record_property で残した長いツールループの指標（`context_*` の property。
複数の XML なら和）。
`runs` は数えた JUnit XML の数（同じ eval の実行回数）、`cases` は testcase ごとの通過の割合（`summarize_runs`）。
`args_judge_model` はツールの引数の意味の一致を判定したモデル（空なら意味の一致を使っていない）。
"""

from __future__ import annotations

import datetime
import json
import os
import xml.etree.ElementTree as ET


def summarize_junit(path: str) -> dict:
    total = failures = errors = skipped = 0
    if os.path.exists(path):
        root = ET.parse(path).getroot()
        for s in root.findall("testsuite") or [root]:
            total += int(s.get("tests", 0))
            failures += int(s.get("failures", 0))
            errors += int(s.get("errors", 0))
            skipped += int(s.get("skipped", 0))
    passed = total - failures - errors - skipped
    return {
        "total": total, "passed": passed, "failed": failures + errors, "skipped": skipped,
        "pass_rate": round(passed / total, 3) if total else 0.0,
    }


def summarize_runs(paths: list[str]) -> dict:
    """複数の JUnit XML（同じ eval の複数回の実行）を `summarize_junit` で数えて合計し、`runs`（在る XML の数）と
    `cases`（testcase の `classname::name` ごとの通過の割合。分母は `runs` で、skip とその回に無いケースは
    通過に数えない。小数 3 桁）を足す。無い XML は数えない。"""
    paths = [p for p in paths if os.path.exists(p)]
    parts = [summarize_junit(p) for p in paths]
    total, passed = sum(p["total"] for p in parts), sum(p["passed"] for p in parts)
    seen: dict[str, int] = {}
    for path in paths:
        for tc in ET.parse(path).getroot().iter("testcase"):
            name = f"{tc.get('classname')}::{tc.get('name')}" if tc.get("classname") else tc.get("name", "")
            ok = not any(tc.find(tag) is not None for tag in ("failure", "error", "skipped"))
            seen[name] = seen.get(name, 0) + ok
    return {
        "total": total, "passed": passed, "failed": sum(p["failed"] for p in parts),
        "skipped": sum(p["skipped"] for p in parts), "pass_rate": round(passed / total, 3) if total else 0.0,
        "runs": len(paths), "cases": {n: round(ok / len(paths), 3) for n, ok in seen.items()},
    }


CONTEXT_COUNTS = ("model_calls", "overflow_calls", "compactions", "total_tokens")


def context_metrics(path: str) -> dict:
    """JUnit XML の testcase の property `context_<名前>` の和（CONTEXT_COUNTS）と、和から計算した
    `overflow_rate`（窓超過の呼び出し / モデルの呼び出し）。property が 1 つも無ければ {}。"""
    if not os.path.exists(path):
        return {}
    found = {}
    for prop in ET.parse(path).getroot().iter("property"):
        name = prop.get("name") or ""
        if name.startswith("context_") and (name := name.removeprefix("context_")) in CONTEXT_COUNTS:
            found[name] = found.get(name, 0) + int(float(prop.get("value", 0)))
    if not found:
        return {}
    metrics = {name: found.get(name, 0) for name in CONTEXT_COUNTS}
    calls = metrics["model_calls"]
    metrics["overflow_rate"] = round(metrics["overflow_calls"] / calls, 3) if calls else 0.0
    return metrics


def sum_context(paths: list[str]) -> dict:
    """XML ごとの `context_metrics` の和（`overflow_rate` は和から計算し直す）。どれにも property が無ければ {}。"""
    found = [m for m in map(context_metrics, paths) if m]
    if not found:
        return {}
    metrics = {name: sum(m[name] for m in found) for name in CONTEXT_COUNTS}
    calls = metrics["model_calls"]
    metrics["overflow_rate"] = round(metrics["overflow_calls"] / calls, 3) if calls else 0.0
    return metrics


def make_record(summary: dict, *, model: str, provider: str, runner: str, profile: str,
                small_model: str, today: datetime.date, vulnerabilities: dict | None = None,
                context: dict | None = None, args_judge_model: str = "") -> dict:
    """`vulnerabilities` は lock ごとの {"ids": [...], "error": 文字列 or None}（無ければ {}）。
    `context` は context_metrics か sum_context の結果（無ければ {}）。
    `args_judge_model` は引数の意味の一致を判定したモデル（空なら未指定）。"""
    return {"date": today.isoformat(), "model": model, **summary, "provider": provider, "runner": runner,
            "profile": profile, "small_model": small_model,
            "vulnerabilities": vulnerabilities or {}, "context": context or {},
            "args_judge_model": args_judge_model}


def count_runs(history_path: str, *, provider: str, year_month: str) -> int:
    if not os.path.exists(history_path):
        return 0
    with open(history_path, encoding="utf-8") as f:
        rows = [json.loads(line) for line in f if line.strip()]
    return sum(
        1 for r in rows
        if r.get("provider", "ollama") == provider and str(r.get("date", "")).startswith(year_month + "-")
    )


def check_budget(count: int, limit: int, *, provider: str) -> tuple[bool, str]:
    if count >= limit:
        return False, f"今月の {provider} の実行は {count} 回で、上限 {limit} 回に達した"
    return True, f"今月の {provider} の実行は {count} 回（上限 {limit} 回）"
