"""Every `status` and `error` string the Lambda entry point returns is in the
contract table of `docs/architecture/serverless.md` (the section that puts the
Docker and the Lambda entry points side by side).

Only the constants are checked: an exception's class name (`type(exc).__name__`)
is not one, and the table says "the class name" for it."""
import ast
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
DOC = REPO / "docs" / "architecture" / "serverless.md"
HANDLER = REPO / "agent" / "dak_agent" / "lambda_handler.py"
HEADING = "### 2 つの入口の契約"


def _constants(node: ast.expr) -> set[str]:
    """The string constants `node` can be: itself, or both arms of `a if c else b`."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, ast.IfExp):
        return _constants(node.body) | _constants(node.orelse)
    return set()


def _returned_values(key: str) -> set[str]:
    """The string constants the handler puts under `key` in a dict literal, or
    assigns to a variable named `key` (`status = "timed_out"`, returned as
    `{"status": status}`)."""
    values = set()
    for node in ast.walk(ast.parse(HANDLER.read_text())):
        if isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values):
                if isinstance(k, ast.Constant) and k.value == key:
                    values |= _constants(v)
        elif isinstance(node, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == key for t in node.targets):
                values |= _constants(node.value)
    return values


def _table_section() -> str:
    """From the table's heading to the line before the next `### ` heading."""
    lines = DOC.read_text().splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(HEADING))
    end = next(i for i in range(start + 1, len(lines)) if lines[i].startswith("### "))
    return "\n".join(lines[start:end])


def _missing(key: str) -> list[str]:
    values = _returned_values(key)
    assert values, f"no `{key}` constant found in {HANDLER.name}: the walk is broken"
    section = _table_section()
    return sorted(v for v in values if f"`{v}`" not in section)


def test_every_lambda_status_is_in_the_contract_table():
    missing = _missing("status")
    assert not missing, f"`status` values not in the contract table of {DOC.name}: {missing}"


def test_every_lambda_error_is_in_the_contract_table():
    missing = _missing("error")
    assert not missing, f"`error` values not in the contract table of {DOC.name}: {missing}"


def test_a_status_assigned_to_a_variable_is_checked_too(tmp_path, monkeypatch):
    source = HANDLER.read_text()
    old = 'status = "timed_out"'
    assert old in source
    handler = tmp_path / "lambda_handler.py"
    handler.write_text(source.replace(old, 'status = "not_in_the_table"'))
    monkeypatch.setattr(sys.modules[__name__], "HANDLER", handler)
    with pytest.raises(AssertionError, match="not_in_the_table"):
        test_every_lambda_status_is_in_the_contract_table()
