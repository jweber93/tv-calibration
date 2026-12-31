"""#883: rejected LLM/preferences requests must not apply earlier valid fields."""

from __future__ import annotations

from fastapi.testclient import TestClient

import server as server_module
from server import app, _sessions


def test_prefs_reject_invalid_damping_without_applying_other_fields():
    with TestClient(app) as client:
        before = client.get("/api/prefs").json()
        resp = client.post(
            "/api/prefs", json={"signal_range": "limited", "autocal_damping": 9}
        )
        assert resp.status_code == 400
        assert client.get("/api/prefs").json() == before


def test_llm_configure_reject_invalid_field_keeps_live_state():
    with TestClient(app) as client:
        sid = client.post("/api/session", json={"tv_key": "u8g"}).json()["id"]
        resp = client.post(
            f"/api/session/{sid}/llm/configure",
            json={"endpoint": "http://old:4000", "model": "old-model"},
        )
        assert resp.status_code == 200
        before_cfg = dict(_sessions[sid]["llm_config"])
        before_prefs = dict(server_module._prefs.get("llm", {}))

        bad_payloads = [
            {"endpoint": "http://new:4000", "model": "new-model", "temperature": 9.0},
            {"endpoint": "http://new:4000", "model": "new-model", "timeout": 0},
        ]
        for payload in bad_payloads:
            resp = client.post(f"/api/session/{sid}/llm/configure", json=payload)
            assert resp.status_code == 400, payload
            assert _sessions[sid]["llm_config"] == before_cfg
            assert server_module._prefs.get("llm", {}) == before_prefs
