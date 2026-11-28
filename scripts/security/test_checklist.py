"""The security review checklist is the single source of the items a reviewer
(or an LLM) must look at. Run: `uv run --no-project --with pytest pytest scripts -q`."""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CHECKLIST = ROOT / "docs" / "security" / "review-checklist.md"
HEADING = "## LLM が見る項目"


def checklist_items():
    """The bullet items under HEADING (up to the next heading)."""
    lines = CHECKLIST.read_text(encoding="utf-8").splitlines()
    start = lines.index(HEADING) + 1
    items = []
    for line in lines[start:]:
        if line.startswith("#"):
            break
        if line.startswith("- "):
            items.append(line[2:].strip())
    return items


def test_checklist_has_items():
    items = checklist_items()
    assert len(items) >= 6
    assert all(items)


def test_claude_md_points_to_the_checklist():
    text = (ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    assert "docs/security/review-checklist.md" in text


def atx_heading(line):
    """(level, content) of an ATX heading line: content without the surrounding spaces and the closing `#` sequence."""
    m = re.fullmatch(r" {0,3}(#{1,6})(?:[ \t]+(.*?))??(?:[ \t]+#+)?[ \t]*", line)
    return m and (len(m.group(1)), (m.group(2) or "").strip(" \t"))


def section(path, heading):
    """Lines after the `heading` line up to the next ATX heading of the same or higher level, leaving out code fences
    (the fence lines and what is inside), so a word only in a code example does not count as part of the section.

    Follows CommonMark for ATX headings (up to 3 spaces of indent, 1-6 `#`, then a space, a tab or the line end; the
    start heading matches by level and content, see `atx_heading`) and
    fenced code blocks (an opening fence of 3+ backticks or tildes, up to 3 spaces of indent, a backtick fence's info
    string without backticks; a closing fence of the same character at least as long, then only spaces or tabs).
    Containers (lists, block quotes), setext headings and HTML blocks are not tracked.
    """
    start = atx_heading(heading)
    assert start, f"{heading!r} is not an ATX heading"
    level = start[0]
    body = None  # None until the heading is found outside a fence
    fence = None
    # CommonMark ends a line only at \n, \r\n or \r (splitlines() also splits at U+2028 and others)
    for line in re.split(r"\r\n|\r|\n", path.read_text(encoding="utf-8")):
        if fence is None:
            opening = re.match(r" {0,3}(`{3,}|~{3,})(.*)$", line)
            if opening and not (opening.group(1)[0] == "`" and "`" in opening.group(2)):
                fence = opening.group(1)
                continue
            found = atx_heading(line)
            if body is None:
                if found == start:
                    body = []
                continue
            if found and found[0] <= level:
                break
            body.append(line)
        else:
            closing = re.match(r" {0,3}(`{3,}|~{3,})[ \t]*$", line)
            if closing and closing.group(1)[0] == fence[0] and len(closing.group(1)) >= len(fence):
                fence = None
    assert body is not None, f"{heading} not found outside a code fence in {path}"
    return "\n".join(body)


def test_claude_md_has_dev_rules():
    rules = section(ROOT / "CLAUDE.md", "## 規約")
    for word in ("推測", "IaC", "呼び出し元のアプリ"):
        assert word in rules, word


def test_section_skips_headings_inside_code_fences(tmp_path):
    doc = tmp_path / "doc.md"
    doc.write_text(
        "## 規約\n- a\n```bash\n## not a heading\n```\n"
        "~~~\n## not a heading\n~~~\n"
        "````md\n```\n## not a heading\n```\n````\n- b\n## 次\n- c\n",
        encoding="utf-8",
    )
    rules = section(doc, "## 規約")
    assert "- b" in rules
    assert "- c" not in rules


def test_section_leaves_out_code_fences(tmp_path):
    doc = tmp_path / "doc.md"
    doc.write_text("## 規約\n- a\n```md\n- IaC の例\n```\n~~~\nIaC\n~~~\n- b\n## 次\n", encoding="utf-8")
    rules = section(doc, "## 規約")
    assert "- a" in rules and "- b" in rules
    assert "IaC" not in rules and "```" not in rules and "~~~" not in rules


def test_section_follows_commonmark_fences_and_headings(tmp_path):
    doc = tmp_path / "doc.md"
    doc.write_text(
        "## 規約\n- a\n"
        "```md`\n- b\n"  # a backtick in a backtick fence's info string: not a fence
        "## 次\n- c\n",
        encoding="utf-8",
    )
    assert "- c" not in section(doc, "## 規約")
    doc.write_text("## 規約\n```\n```\t\n- b\n## 次\n- c\n", encoding="utf-8")  # closing fence with a trailing tab
    assert "- c" not in section(doc, "## 規約")
    doc.write_text("## 規約\n```\n```~~~\n## not a heading\n```\n- b\n## 次\n- c\n", encoding="utf-8")
    rules = section(doc, "## 規約")
    assert "- b" in rules and "- c" not in rules
    doc.write_text("## 規約\n- a\n    ## code, not a heading\n- b\n   ## 次\n- c\n", encoding="utf-8")  # up to 3 spaces of indent
    rules = section(doc, "## 規約")
    assert "- b" in rules and "- c" not in rules
    doc.write_text("```\n## 規約\n- x\n```\n## 規約\n- a\n## 次\n", encoding="utf-8")  # the heading inside a fence is not the section
    rules = section(doc, "## 規約")
    assert "- a" in rules and "- x" not in rules


def test_section_reads_the_heading_and_lines_as_commonmark(tmp_path):
    doc = tmp_path / "doc.md"
    doc.write_text(" ## 規約  \n- a 注記\u2028## 例\n- b\n## 次\n- c\n", encoding="utf-8")
    rules = section(doc, "## 規約")
    assert "- b" in rules and "- c" not in rules
    doc.write_text("## 規約\n- b\n## 次\n- c\n", encoding="utf-8")
    rules = section(doc, " ## 規約")  # an indented heading argument keeps its level
    assert "- b" in rules and "- c" not in rules
    doc.write_text("## ###\n- b\n## 次\n- c\n", encoding="utf-8")
    rules = section(doc, "##")  # an empty heading: the closing sequence is not content
    assert "- b" in rules and "- c" not in rules
    with pytest.raises(AssertionError, match="not an ATX heading"):
        section(doc, "規約")
    for start in ("##  規約", "## 規約 ##", "##\t規約\t#####  "):  # the same ATX heading content
        doc.write_text(f"{start}\n- b\n## 次\n- c\n", encoding="utf-8")
        rules = section(doc, "## 規約")
        assert "- b" in rules and "- c" not in rules, start


def test_agents_md_has_dev_rules():
    rules = section(ROOT / "AGENTS.md", "### General Rules")
    for word in ("admin", "推測", "IaC", "呼び出し元のアプリ"):
        assert word in rules, word


def test_checklist_has_caller_app_and_dev_env_items():
    items = checklist_items()
    assert any("呼び出し元のアプリ" in item for item in items)
    assert any("IaC" in item for item in items)
