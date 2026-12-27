"""LITELLM_ENDPOINT / LITELLM_MODEL seed the AI assistant (#837)."""

import json

import pytest
from fastapi.testclient import TestClient

import server as srv

_ENV = {"endpoint": "http://env-litellm:4000", "model": "env-model"}


@pytest.fixture
def prefs_file(monkeypatch, tmp_path):
    path = tmp_path / ".prefs.json"
    monkeypatch.setattr(srv, "_PREFS_PATH", path)
    monkeypatch.setattr(srv, "_prefs", {**srv._prefs, "llm": {"endpoint": "", "model": ""}})
    monkeypatch.setattr(srv, "_llm_config", dict(_ENV))  # what the env vars leave
    yield path


def test_prefs_report_env_defaults(prefs_file):
    assert TestClient(srv.app).get("/api/prefs").json()["llm"] == _ENV


def test_unrelated_save_does_not_pin_env_defaults(prefs_file):
    r = TestClient(srv.app).post("/api/prefs", json={"watch_folder": "/tmp/w"})
    assert r.json()["llm"] == _ENV
    assert json.loads(prefs_file.read_text())["llm"] == {"endpoint": "", "model": ""}

    srv._llm_config.update({"endpoint": "http://new-litellm:4000"})  # env changed, restart
    srv._load_prefs()
    assert TestClient(srv.app).get("/api/prefs").json()["llm"]["endpoint"] == "http://new-litellm:4000"


def test_saved_value_wins_per_field(prefs_file):
    client = TestClient(srv.app)
    assert client.post("/api/prefs", json={"llm_endpoint": "http://chosen:4000"}).status_code == 200
    assert client.get("/api/prefs").json()["llm"] == {"endpoint": "http://chosen:4000", "model": _ENV["model"]}

    srv._llm_config.update(_ENV)  # env changed, then restart
    srv._load_prefs()
    assert TestClient(srv.app).get("/api/prefs").json()["llm"] == {
        "endpoint": "http://chosen:4000",
        "model": _ENV["model"],
    }


def test_saved_prefs_file_wins_over_env(prefs_file):
    prefs_file.write_text(json.dumps({"llm": {"endpoint": "http://file:4000", "model": "file-model"}}))
    srv._load_prefs()
    assert TestClient(srv.app).get("/api/prefs").json()["llm"] == {
        "endpoint": "http://file:4000",
        "model": "file-model",
    }


def test_new_session_inherits_env_defaults(prefs_file):
    r = TestClient(srv.app).post("/api/session", json={"tv_key": "u8g"})
    assert r.status_code == 200
    assert r.json()["llm_config"] == _ENV
