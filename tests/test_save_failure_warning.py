"""#878: a failed session save must warn in the session view until a save succeeds."""

from __future__ import annotations

from fastapi.testclient import TestClient

import calibrator.session as session_module
from server import app, _sessions


def _make_csv():
    header = "Date and time\tR\tG\tB\tY\tx\ty\tmsec"
    lines = [header]
    for i, pct in enumerate(range(0, 101, 10)):
        v = round(pct / 100 * 255)
        Y = pct / 100 * 120.0 if pct > 0 else 0.01
        lines.append(f"01/01/2024 12:00:{i:02d}\t{v}\t{v}\t{v}\t{Y:.2f}\t0.3127\t0.3290\t50")
    return "\n".join(lines)


def test_import_save_failure_warning_clears_on_next_save(monkeypatch):
    with TestClient(app) as client:
        sid = client.post("/api/session", json={"tv_key": "u8g"}).json()["id"]
        assert client.post(f"/api/session/{sid}/mode", json={"mode": "SDR"}).status_code == 200
        assert client.post(f"/api/session/{sid}/prepared").status_code == 200

        real_write = session_module.atomic_write_text

        def fail_write(*args, **kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(session_module, "atomic_write_text", fail_write)
        resp = client.post(
            f"/api/session/{sid}/import/zro",
            files={"file": ("test.csv", _make_csv().encode(), "text/csv")},
        )
        assert resp.status_code == 200
        warnings = resp.json()["session"]["warnings"]
        assert any("not saved" in w.lower() for w in warnings), warnings

        session = _sessions[sid]
        assert "_save_failed" not in session_module.serialize_session(session)

        monkeypatch.setattr(session_module, "atomic_write_text", real_write)
        resp = client.post(f"/api/session/{sid}/next")
        assert resp.status_code == 200
        assert not any("not saved" in w.lower() for w in resp.json()["warnings"])
        assert not _sessions[sid].get("_save_failed")
