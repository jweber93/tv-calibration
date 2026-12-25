"""Tests for scripts/check_pr_template.py, the PR description gate."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.check_pr_template import REQUIRED_HEADINGS, find_errors, main

TEMPLATE = Path(__file__).resolve().parents[1] / ".github" / "pull_request_template.md"


@pytest.fixture
def filled_body() -> str:
    body = TEMPLATE.read_text(encoding="utf-8")
    for old, new in (
        ("[ ] Bug fix", "[x] Bug fix"),
        ("[e.g., ArgyllCMS wrapper, UI/Display output, Python data orchestration]", "CI"),
        ("* **The Problem:**", "* **The Problem:** It broke."),
        ("* **The Solution:**", "* **The Solution:** Fixed it."),
    ):
        assert old in body, f"Template no longer contains {old!r}"
        body = body.replace(old, new)
    return body


def test_filled_template_passes(filled_body):
    assert find_errors(filled_body) == []


def test_untouched_template_fails_every_content_rule():
    errors = "\n".join(find_errors(TEMPLATE.read_text(encoding="utf-8")))
    assert "type of change" in errors
    assert "Component(s) affected" in errors
    assert "The Problem" in errors
    assert "The Solution" in errors


@pytest.mark.parametrize("body", ["", "  \n\n"])
def test_empty_body_fails(body):
    assert len(find_errors(body)) == 1


@pytest.mark.parametrize("heading", REQUIRED_HEADINGS)
def test_missing_heading_is_named(filled_body, heading):
    errors = find_errors(filled_body.replace(heading, ""))
    assert errors == [f"Missing required section: {heading!r}"]


def test_deleting_the_type_line_does_not_bypass_the_check(filled_body):
    body = "\n".join(ln for ln in filled_body.splitlines() if "**Type of change:**" not in ln)
    assert any("type of change" in e for e in find_errors(body))


def test_crlf_body_with_empty_field_fails(filled_body):
    """GitHub's web editor submits CRLF line endings."""
    body = filled_body.replace("The Problem:** It broke.", "The Problem:**").replace("\n", "\r\n")
    assert find_errors(body) == ["* **The Problem:** must not be left empty"]


@pytest.mark.parametrize("body, code", [(None, 1), ("nope", 1)])
def test_main_reads_the_event_payload(tmp_path, monkeypatch, capsys, body, code):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"body": body}}), encoding="utf-8")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    assert main([]) == code
    assert "::error::" in capsys.readouterr().out


def test_main_accepts_a_file(tmp_path, filled_body):
    path = tmp_path / "body.md"
    path.write_text(filled_body, encoding="utf-8")
    assert main([str(path)]) == 0
