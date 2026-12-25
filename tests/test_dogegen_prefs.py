"""DOGEGEN_* env values stay in effect until the user saves Dogegen settings."""

import json

import pytest
from fastapi.testclient import TestClient

import server as srv

_ENV_CONFIG = {"path": "/env/Dogegen.exe", "resolve_host": "env-host", "window_pct": 18, "maxcll": 800}
_ENV_AGENT = "http://env-agent:7071"


@pytest.fixture
def prefs_file(monkeypatch, tmp_path):
    path = tmp_path / ".prefs.json"
    monkeypatch.setattr(srv, "_PREFS_PATH", path)
    monkeypatch.setattr(srv, "_prefs", {**srv._prefs, "dogegen": {}, "dogegen_agent_url": ""})
    monkeypatch.setattr(srv, "_dogegen_config", dict(_ENV_CONFIG))  # what the env vars leave
    monkeypatch.setattr(srv, "_dogegen_status_payload", lambda url_override=None: {})
    before = srv._dogegen_agent.get()
    srv._dogegen_agent.set(_ENV_AGENT)
    yield path
    srv._dogegen_agent.set(before)


def test_prefs_report_the_values_in_use(prefs_file):
    body = TestClient(srv.app).get("/api/prefs").json()
    assert body["dogegen"] == _ENV_CONFIG
    assert body["dogegen_agent_url"] == _ENV_AGENT


def test_unrelated_save_does_not_pin_the_env_values(prefs_file):
    r = TestClient(srv.app).post("/api/prefs", json={"watch_folder": "/tmp/w"})
    assert r.json()["dogegen"] == _ENV_CONFIG
    assert r.json()["dogegen_agent_url"] == _ENV_AGENT
    saved = json.loads(prefs_file.read_text())
    assert saved["dogegen"] == {}
    assert saved["dogegen_agent_url"] == ""

    srv._dogegen_config["maxcll"] = 4000  # env changed, then restart
    srv._dogegen_agent.set("http://new-agent:7071")
    srv._load_prefs()
    assert srv._dogegen_config["maxcll"] == 4000
    assert srv._dogegen_agent.get() == "http://new-agent:7071"


def test_saved_values_win_over_env_after_restart(prefs_file):
    r = TestClient(srv.app).post(
        "/api/dogegen/config", json={"window_pct": 25, "agent_url": "http://chosen:7071/"}
    )
    assert r.status_code == 200
    saved = json.loads(prefs_file.read_text())
    assert saved["dogegen"] == {"window_pct": 25}  # only what the request set

    srv._dogegen_config.update(_ENV_CONFIG)
    srv._dogegen_agent.set(_ENV_AGENT)
    srv._load_prefs()
    assert srv._dogegen_config == {**_ENV_CONFIG, "window_pct": 25}
    assert srv._dogegen_agent.get() == "http://chosen:7071"


def test_later_save_keeps_earlier_fields(prefs_file):
    client = TestClient(srv.app)
    client.post("/api/dogegen/config", json={"window_pct": 25})
    client.post("/api/dogegen/config", json={"maxcll": 600})
    assert json.loads(prefs_file.read_text())["dogegen"] == {"window_pct": 25, "maxcll": 600}


@pytest.mark.parametrize(
    "bad",
    [
        {"path": "/x", "window_pct": 0},
        {"window_pct": 25, "maxcll": -1},
        {"maxcll": 600, "agent_url": "junk"},
    ],
)
def test_rejected_request_changes_nothing(prefs_file, bad):
    assert TestClient(srv.app).post("/api/dogegen/config", json=bad).status_code == 400
    assert srv._dogegen_config == _ENV_CONFIG
    assert srv._dogegen_agent.get() == _ENV_AGENT
    assert not prefs_file.exists()


def test_blank_values_do_not_hide_the_env(prefs_file):
    client = TestClient(srv.app)
    client.post("/api/dogegen/config", json={"path": "", "resolve_host": "", "agent_url": ""})
    srv._dogegen_config.update(_ENV_CONFIG)
    srv._dogegen_agent.set(_ENV_AGENT)
    srv._load_prefs()
    assert srv._dogegen_config == _ENV_CONFIG
    assert srv._dogegen_agent.get() == _ENV_AGENT
