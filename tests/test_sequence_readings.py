"""XYZ readings from a patch-sequence run survive from bridge to session file (#746)."""

import json
import sys
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

import server as srv
from calibrator import session as session_module
from calibrator.utils import get_all_measurements

sys.path.insert(0, str(Path(__file__).parent.parent / "tools" / "zro-bridge"))

import bridge  # noqa: E402
from backends import argyll_backend  # noqa: E402

_XYZ = {"X": 26.7, "Y": 28.4, "Z": 30.3, "x": 0.31, "y": 0.33}


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(srv, "SESSION_STORE_DIR", tmp_path)
    srv._sessions.clear()
    srv._zro_bridge.set("http://bridge:7070")
    yield TestClient(srv.app)
    srv._sessions.clear()
    srv._zro_bridge.set("")


@pytest.fixture
def real_bridge(monkeypatch):
    """Route server.httpx.post into the real bridge app with a stubbed meter."""
    reading = {"ok": True, "method": "argyll", "raw": "...", **_XYZ}

    async def fake_read(*args, **kwargs):
        return dict(reading)

    monkeypatch.setitem(bridge._config, "backend", "argyll")
    monkeypatch.setattr(argyll_backend, "read_xyz_async", fake_read)
    bridge_client = TestClient(bridge.app)

    def post(url, json, timeout):
        return bridge_client.post("/measure/sequence", json=json)

    with patch("server.httpx.post", side_effect=post):
        yield reading


def _new_session(client, mode="SDR"):
    sid = client.post("/api/session", json={"tv_key": "u8g"}).json()["id"]
    client.post(f"/api/session/{sid}/mode", json={"mode": mode})
    return sid


def _run(client, sid, count):
    patches = [
        {"nits": 100, "r": i, "g": 0, "b": 0, "priority": "high", "label": f"p{i}"}
        for i in range(count)
    ]
    return client.post(f"/api/session/{sid}/suggested-patches/run", json={"patches": patches})


def test_readings_reach_response_and_session_file(client, real_bridge, tmp_path):
    sid = _new_session(client)
    r = _run(client, sid, 7)
    assert r.status_code == 200
    assert r.json()["results"][0]["Y"] == 28.4

    saved = json.loads((tmp_path / f"{sid}.json").read_text())
    readings = saved["sequence_readings"]
    assert [x["requested_label"] for x in readings] == [f"p{i}" for i in range(7)]
    assert readings[6]["requested_rgb"] == [6, 0, 0]
    assert {k: readings[0][k] for k in _XYZ} == _XYZ
    assert readings[0]["mode"] == "SDR"
    assert session_module.deserialize_session(saved)["sequence_readings"] == readings

    view = client.get(f"/api/session/{sid}").json()
    assert view["sequence_reading_count"] == 7


def test_readings_are_not_analysed(client, real_bridge):
    sid = _new_session(client)
    _run(client, sid, 3)
    session = srv.store.get(sid)
    for bucket in ("pre", "post", "wb", "lum", "gamma", "cms"):
        assert session[f"{bucket}_measurements"] == []
    assert get_all_measurements(session) == []


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), "28.4", None, True])
def test_invalid_reading_is_failed_and_not_saved(client, bad):
    sid = _new_session(client)
    result = {"index": 0, "label": "p0", "rgb": [0, 0, 0], "ok": True, **_XYZ, "Y": bad}
    body = json.dumps({"results": [result]}).encode()

    def post(url, json, timeout):
        return httpx.Response(200, content=body, request=httpx.Request("POST", url))

    with patch("server.httpx.post", side_effect=post):
        r = _run(client, sid, 1)
    assert r.status_code == 200
    assert (r.json()["succeeded"], "Y" in r.json()["results"][0]) == (0, False)
    assert client.get(f"/api/session/{sid}").json()["sequence_reading_count"] == 0


def test_failed_result_keeps_the_bridge_error(client):
    sid = _new_session(client)
    result = {"index": 0, "ok": False, "error": "no meter", **_XYZ}

    def post(url, json, timeout):
        return httpx.Response(200, json={"results": [result]}, request=httpx.Request("POST", url))

    with patch("server.httpx.post", side_effect=post):
        out = _run(client, sid, 1).json()["results"][0]
    assert (out["error"], "Y" in out) == ("no meter", False)


def test_partial_reading_is_not_stored(client):
    sid = _new_session(client)
    srv.store.add_sequence_readings(sid, [{"ok": True, "Y": 1.0}])
    assert srv.store.get(sid)["sequence_readings"] == []


def test_trigger_only_backend_saves_nothing(client):
    sid = _new_session(client)

    def post(url, json, timeout):
        results = [{"index": 0, "label": "p0", "rgb": [0, 0, 0], "ok": True}]
        return httpx.Response(200, json={"results": results}, request=httpx.Request("POST", url))

    with patch("server.httpx.post", side_effect=post):
        assert _run(client, sid, 1).json()["succeeded"] == 1
    assert srv.store.get(sid)["sequence_readings"] == []


def test_repass_dispatch_saves_readings(client, real_bridge):
    sid = _new_session(client)
    r = client.post(
        f"/api/session/{sid}/repass", json={"action": "repatch", "patches": ["White 50%"]},
    )
    assert r.json()["decision"]["dogegen_dispatched"] is True
    assert r.json()["session"]["sequence_reading_count"] == 1


def test_oldest_readings_are_dropped_past_the_cap(client, real_bridge, monkeypatch):
    monkeypatch.setattr(session_module, "MAX_SEQUENCE_READINGS", 4)
    sid = _new_session(client)
    _run(client, sid, 6)
    kept = srv.store.get(sid)["sequence_readings"]
    assert [x["requested_label"] for x in kept] == ["p2", "p3", "p4", "p5"]


def test_session_deleted_mid_run_still_returns_results(client, real_bridge):
    sid = _new_session(client)
    srv.store.add_sequence_readings("gone", [{"ok": True, **_XYZ}])
    assert srv.store.get(sid)["sequence_readings"] == []
