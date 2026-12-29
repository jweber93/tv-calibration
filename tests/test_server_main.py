"""#880: running server.py directly must bind loopback and not auto-reload."""

from __future__ import annotations

import runpy
from pathlib import Path

import uvicorn


def test_server_main_binds_loopback_without_reload(tmp_path, monkeypatch):
    repo_root = Path(__file__).resolve().parents[1]
    script = tmp_path / "server_under_test.py"
    script.write_text((repo_root / "server.py").read_text(encoding="utf-8"), encoding="utf-8")
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: calls.append(k))

    runpy.run_path(str(script), run_name="__main__")

    assert len(calls) == 1
    kwargs = calls[0]
    assert kwargs["host"] == "127.0.0.1"
    assert not kwargs.get("reload", False)
