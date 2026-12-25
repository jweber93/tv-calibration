#!/usr/bin/env python3
"""Check that a pull request body follows .github/pull_request_template.md.

Reads the pull_request event from GITHUB_EVENT_PATH. To check a draft body
locally, pass a file:  python3 scripts/check_pr_template.py body.md
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

REQUIRED_HEADINGS = (
    "## 📺 Overview",
    "### What does this PR do?",
    "## 🛠️ Technical Context & Implementation",
    "## 🧪 Testing & Validation",
    "## 🧼 Checklist",
)
REQUIRED_FIELDS = ("* **The Problem:**", "* **The Solution:**")


def find_errors(body: str) -> list[str]:
    """Return one message per template violation, empty when the body is fine."""
    body = body.strip()
    if not body:
        return ["PR body is empty — please fill in the pull request template."]

    errors = [
        f"Missing required section: {heading!r}"
        for heading in REQUIRED_HEADINGS
        if heading not in body
    ]

    type_line = next((ln for ln in body.splitlines() if "**Type of change:**" in ln), "")
    if "[x]" not in type_line.lower():
        errors.append("Select at least one type of change — replace [ ] with [x]")

    if "[e.g., ArgyllCMS wrapper" in body:
        errors.append("Replace the placeholder in 'Component(s) affected'")

    for field in REQUIRED_FIELDS:
        _, found, rest = body.partition(field)
        if found and not rest.split("\n", 1)[0].strip():
            errors.append(f"{field} must not be left empty")

    return errors


def main(argv: list[str]) -> int:
    if argv:
        body = Path(argv[0]).read_text(encoding="utf-8")
    else:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        body = event["pull_request"]["body"] or ""

    errors = find_errors(body)
    for error in errors:
        print(f"::error::{error}")
    if errors:
        return 1
    print("PR template check passed ✓")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
