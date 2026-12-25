"""ZRO_BRIDGE_URL stays in effect until the user saves a bridge URL (#747)."""

import json

import pytest
from fastapi.testclient import TestClient

import server as srv

_ENV = "http://env-bridge:7070"


@pytest.fixture
def prefs_file(monkeypatch, tmp_path):
    path = tmp_path / ".prefs.json"
    monkeypatch.setattr(srv, "_PREFS_PATH", path)
    monkeypatch.setattr(srv, "_prefs", {**srv._prefs, "bridge_url": ""})
    before = srv._zro_bridge.get()
    srv._zro_bridge.set(_ENV)  # what the env var leaves at startup
    yield path
    srv._zro_bridge.set(before)


def test_prefs_report_the_url_in_use(prefs_file):
    assert TestClient(srv.app).get("/api/prefs").json()["bridge_url"] == _ENV


def test_unrelated_save_does_not_pin_the_env_url(prefs_file):
    r = TestClient(srv.app).post("/api/prefs", json={"watch_folder": "/tmp/w"})
    assert r.json()["bridge_url"] == _ENV
    assert json.loads(prefs_file.read_text())["bridge_url"] == ""

    srv._zro_bridge.set("http://new-env:7070")  # env changed, then restart
    srv._load_prefs()
    assert srv._zro_bridge.get() == "http://new-env:7070"


def test_saved_url_wins_over_env_after_restart(prefs_file):
    client = TestClient(srv.app)
    assert client.post("/api/bridge/url", json={"url": "http://chosen:7070/"}).status_code == 200
    srv._zro_bridge.set(_ENV)
    srv._load_prefs()
    assert srv._zro_bridge.get() == "http://chosen:7070"


@pytest.mark.parametrize("bad", ["   ", "junk", "ftp://x"])
def test_rejected_url_changes_nothing(prefs_file, bad):
    client = TestClient(srv.app)
    assert client.post("/api/bridge/url", json={"url": bad}).status_code == 400
    assert client.get("/api/prefs").json()["bridge_url"] == _ENV
    assert not prefs_file.exists()


def test_clearing_the_url_drops_the_saved_pref(prefs_file):
    client = TestClient(srv.app)
    client.post("/api/bridge/url", json={"url": "http://chosen:7070"})
    client.post("/api/bridge/url", json={"url": ""})
    assert client.get("/api/prefs").json()["bridge_url"] == ""
    assert json.loads(prefs_file.read_text())["bridge_url"] == ""
