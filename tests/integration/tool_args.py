"""Loose comparison of tool-call arguments for the real-LLM smoke tests.

Four ways to compare one argument: exact, ignore_case, number (with a
tolerance) and semantic. Semantic needs a judge LLM and is off by default:
without a judge it falls back to exact (judge_from_env returns no judge unless
DAK_SMOKE_ARGS_JUDGE_MODEL is set).
"""
import os
from dataclasses import dataclass
from typing import Callable, Literal


@dataclass(frozen=True)
class ArgRule:
    mode: Literal["exact", "ignore_case", "number", "semantic"] = "exact"
    tolerance: float = 0.0


def _equal(rule: ArgRule, name: str, expected, actual, judge) -> bool:
    if expected == actual:
        return True
    if rule.mode == "ignore_case":
        return str(expected).lower() == str(actual).lower()
    if rule.mode == "number":
        try:
            return abs(float(expected) - float(actual)) <= rule.tolerance
        except (TypeError, ValueError):
            return False
    if rule.mode == "semantic" and judge is not None:
        return bool(judge(name, str(expected), str(actual)))
    return False


def tool_args_match(
    expected: dict,
    actual: dict,
    rules: "dict[str, ArgRule] | None" = None,
    judge: "Callable[[str, str, str], bool] | None" = None,
) -> list[str]:
    """Return the mismatched arguments with reasons (empty list = match).

    Only the expected arguments are checked; extra actual arguments are ignored.
    An argument without a rule is compared exactly.
    """
    problems = []
    for name, want in expected.items():
        if name not in actual:
            problems.append(f"{name}: missing (expected {want!r})")
            continue
        rule = (rules or {}).get(name, ArgRule())
        if not _equal(rule, name, want, actual[name], judge):
            problems.append(f"{name}: expected {want!r} ({rule.mode}), got {actual[name]!r}")
    return problems


def judge_from_env() -> "tuple[Callable[[str, str, str], bool] | None, str]":
    """(judge, model name) from DAK_SMOKE_ARGS_JUDGE_MODEL; (None, "") when it is empty."""
    model = os.getenv("DAK_SMOKE_ARGS_JUDGE_MODEL", "")
    if not model:
        return None, ""

    def judge(name: str, expected: str, actual: str) -> bool:
        import litellm  # the smoke group; imported only when a judge is asked for

        resp = litellm.completion(
            model=model,
            messages=[{"role": "user", "content": (
                f"Do these two values of the tool argument '{name}' mean the same thing? "
                f"Answer only yes or no.\nA: {expected}\nB: {actual}")}],
        )
        return (resp.choices[0].message.content or "").strip().lower().startswith("yes")

    return judge, model
