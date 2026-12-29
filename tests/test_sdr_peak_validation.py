"""#884: SDR peak target validation and persistence across select_mode/restart."""

from __future__ import annotations

from fastapi.testclient import TestClient

from calibrator.session import deserialize_session, serialize_session, session_view
from server import app, _sessions


def _client():
    return TestClient(app)


def test_create_rejects_out_of_range_sdr_peak():
    with _client() as client:
        for value in (9999, 1e9, -5):
            resp = client.post(
                "/api/session", json={"tv_key": "u8g", "sdr_peak_nits": value}
            )
            assert resp.status_code == 400, value


def test_select_sdr_uses_stored_peak_and_survives_restart():
    with _client() as client:
        resp = client.post("/api/session", json={"tv_key": "u8g", "sdr_peak_nits": 200})
        assert resp.status_code == 200
        sid = resp.json()["id"]

        resp = client.post(f"/api/session/{sid}/mode", json={"mode": "SDR"})
        assert resp.status_code == 200

        session = _sessions[sid]
        assert session_view(session)["target"]["peak_nits"] == 200
        restored = deserialize_session(serialize_session(session))
        assert restored["target"].peak_luminance_nits == 200
        assert restored["sdr_peak_nits"] == 200
