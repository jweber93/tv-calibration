"""#881: manual /llm/run must pass the same context as automatic LLM runs."""

from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient

from calcore.models import Measurement
import server as server_module
from server import app, _sessions


class FakeThread:
    calls = []

    def __init__(self, target=None, args=(), kwargs=None, daemon=None):
        self.spec = (target, args, kwargs or {})

    def start(self):
        FakeThread.calls.append(self.spec)


def _measurements():
    return [
        Measurement(
            x=0.3127, y=0.3290, Y=100.0, X=95.0, Z=108.8,
            stimulus_rgb=(255, 255, 255), label="White (100%)",
        ),
        Measurement(
            x=0.3127, y=0.3290, Y=10.0, X=9.5, Z=10.9,
            stimulus_rgb=(128, 128, 128), label="50% Gray",
        ),
    ]


def test_manual_llm_run_matches_automatic_context(monkeypatch):
    monkeypatch.setattr(server_module, "threading", SimpleNamespace(Thread=FakeThread))
    with TestClient(app) as client:
        sid = client.post("/api/session", json={"tv_key": "u8g"}).json()["id"]
        resp = client.post(
            f"/api/session/{sid}/llm/configure",
            json={"endpoint": "http://localhost:4000", "model": "gpt-4o"},
        )
        assert resp.status_code == 200
        session = _sessions[sid]
        session["pre_measurements"] = _measurements()
        session["tv_settings"] = {
            "two_point_wb": {"offset_r": 1},
            "multipoint_wb": {},
            "cms_sliders": {"red_hue": 0},
        }

        FakeThread.calls.clear()
        resp = client.post(f"/api/session/{sid}/llm/run")
        assert resp.status_code == 200
        assert resp.json() == {"status": "running"}
        manual = FakeThread.calls[-1]

        FakeThread.calls.clear()
        server_module._maybe_trigger_llm(sid, session)
        automatic = FakeThread.calls[-1]

        assert manual[0] is automatic[0]
        assert manual[1] == automatic[1]
        assert manual[2] == automatic[2]
        assert manual[2]["tv_key"] == "u8g"
        assert manual[2]["tv_settings"] is not None

        # Both 400 checks stay in place: not configured, then no measurements.
        unconfigured = client.post("/api/session", json={"tv_key": "u8g"}).json()["id"]
        assert client.post(f"/api/session/{unconfigured}/llm/run").status_code == 400
        client.post(
            f"/api/session/{unconfigured}/llm/configure",
            json={"endpoint": "http://localhost:4000", "model": "gpt-4o"},
        )
        assert client.post(f"/api/session/{unconfigured}/llm/run").status_code == 400
