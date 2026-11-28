"""tool_args_match: loose comparison of tool-call arguments (no Docker: run with --noconftest)."""
import sys
import types

import pytest

from tool_args import ArgRule, judge_from_env, tool_args_match


def test_exact_is_the_default():
    assert tool_args_match({"path": "README.md"}, {"path": "README.md"}) == []
    problems = tool_args_match({"path": "README.md"}, {"path": "readme.md"})
    assert len(problems) == 1 and problems[0].startswith("path")


def test_missing_argument_is_reported():
    problems = tool_args_match({"path": "README.md"}, {})
    assert len(problems) == 1 and problems[0].startswith("path")


def test_extra_actual_arguments_are_ignored():
    assert tool_args_match({"path": "a"}, {"path": "a", "encoding": "utf-8"}) == []


def test_ignore_case():
    rules = {"path": ArgRule("ignore_case")}
    assert tool_args_match({"path": "README.md"}, {"path": "readme.MD"}, rules) == []
    assert tool_args_match({"path": "README.md"}, {"path": "other.md"}, rules)


def test_number_within_and_outside_tolerance():
    rules = {"n": ArgRule("number", tolerance=0.5)}
    assert tool_args_match({"n": 10}, {"n": 10.4}, rules) == []
    assert tool_args_match({"n": 10}, {"n": "9.6"}, rules) == []
    assert tool_args_match({"n": 10}, {"n": 10.6}, rules)
    assert tool_args_match({"n": 10}, {"n": "ten"}, rules)


def test_semantic_calls_the_judge_only_when_given():
    calls = []

    def judge(name, expected, actual):
        calls.append((name, expected, actual))
        return True

    rules = {"path": ArgRule("semantic")}
    assert tool_args_match({"path": "README.md"}, {"path": "./README.md"}, rules, judge) == []
    assert calls == [("path", "README.md", "./README.md")]

    assert tool_args_match({"path": "README.md"}, {"path": "./README.md"}, rules, lambda *_: False)


def test_semantic_without_judge_is_exact_and_skips_the_judge_for_equal_values():
    rules = {"path": ArgRule("semantic")}
    assert tool_args_match({"path": "README.md"}, {"path": "README.md"}, rules) == []
    assert tool_args_match({"path": "README.md"}, {"path": "./README.md"}, rules)

    def boom(*_):
        raise AssertionError("judge must not be called for equal values")

    assert tool_args_match({"path": "a"}, {"path": "a"}, rules, boom) == []


def test_judge_is_disabled_by_default(monkeypatch):
    monkeypatch.delenv("DAK_SMOKE_ARGS_JUDGE_MODEL", raising=False)
    assert judge_from_env() == (None, "")
    monkeypatch.setenv("DAK_SMOKE_ARGS_JUDGE_MODEL", "")
    assert judge_from_env() == (None, "")


def test_judge_from_env_asks_the_model_yes_no(monkeypatch):
    seen = {}

    def completion(**kwargs):
        seen.update(kwargs)
        msg = types.SimpleNamespace(content=seen["answer"])
        return types.SimpleNamespace(choices=[types.SimpleNamespace(message=msg)])

    monkeypatch.setitem(sys.modules, "litellm", types.SimpleNamespace(completion=completion))
    monkeypatch.setenv("DAK_SMOKE_ARGS_JUDGE_MODEL", "judge-model")
    judge, name = judge_from_env()
    assert name == "judge-model" and judge is not None

    seen["answer"] = "Yes."
    assert judge("path", "README.md", "./README.md") is True
    assert seen["model"] == "judge-model"
    prompt = str(seen["messages"])
    assert "README.md" in prompt and "./README.md" in prompt
    seen["answer"] = "no"
    assert judge("path", "README.md", "AGENTS.md") is False
    seen["answer"] = None  # a reply with no text content is a "no", not an error
    assert judge("path", "README.md", "AGENTS.md") is False


@pytest.mark.parametrize("given", ["README.md", "./README.md", "/projects/README.md"])
def test_smoke_reads_the_path_relative_to_projects(given):
    from test_smoke_real_llm import project_relative

    assert tool_args_match({"path": "README.md"}, {"path": project_relative(given)}) == []
