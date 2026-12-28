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
    assert json.loads(prefs_file.read_text())["llm"] == {"endpoint": "http://chosen:4000", "model": ""}
    assert client.get("/api/prefs").json()["llm"] == {"endpoint": "http://chosen:4000", "model": _ENV["model"]}

    # Simulate a restart with different env defaults: the saved endpoint must
    # survive, and the model must follow the new env value (not be pinned).
    srv._prefs["llm"] = {"endpoint": "", "model": ""}
    srv._llm_config.update({"endpoint": "http://other:4000", "model": "other-model"})
    srv._load_prefs()
    assert TestClient(srv.app).get("/api/prefs").json()["llm"] == {
        "endpoint": "http://chosen:4000",
        "model": "other-model",
    }


def test_configure_api_key_only_does_not_pin_env(prefs_file, monkeypatch):
    monkeypatch.setattr(srv, "_probe_llm", lambda cfg: (False, ""))
    client = TestClient(srv.app)
    sid = client.post("/api/session", json={"tv_key": "u8g"}).json()["id"]
    r = client.post(f"/api/session/{sid}/llm/configure", json={"api_key": "secret"})
    assert r.status_code == 200
    assert r.json()["configured"] is True
    assert not prefs_file.exists() or json.loads(prefs_file.read_text())["llm"] == {
        "endpoint": "",
        "model": "",
    }


def test_configure_override_then_revert_clears_saved(prefs_file):
    client = TestClient(srv.app)
    sid = client.post("/api/session", json={"tv_key": "u8g"}).json()["id"]
    r = client.post(
        f"/api/session/{sid}/llm/configure",
        json={"endpoint": "http://ollama:11434", "model": "qwen2.5", "api_key": "x"},
    )
    assert r.status_code == 200
    assert json.loads(prefs_file.read_text())["llm"] == {"endpoint": "http://ollama:11434", "model": "qwen2.5"}
    # Saving the env-default payload (as the UI sends on Save) must clear the
    # override, not pin the env values.
    r = client.post(
        f"/api/session/{sid}/llm/configure",
        json={"endpoint": _ENV["endpoint"], "model": _ENV["model"], "api_key": "x"},
    )
    assert r.status_code == 200
    assert json.loads(prefs_file.read_text())["llm"] == {"endpoint": "", "model": ""}


def test_llm_status_reports_env_endpoint(prefs_file, monkeypatch):
    monkeypatch.setattr(srv, "_probe_llm", lambda cfg: (False, ""))
    client = TestClient(srv.app)
    sid = client.post("/api/session", json={"tv_key": "u8g"}).json()["id"]
    body = client.get(f"/api/session/{sid}/llm/status").json()
    assert body["endpoint"] == _ENV["endpoint"]
    assert body["model"] == _ENV["model"]
    assert body["configured"] is True


def test_clearing_saved_endpoint_falls_back_to_env(prefs_file):
    client = TestClient(srv.app)
    client.post("/api/prefs", json={"llm_endpoint": "http://chosen:4000"})
    assert client.post("/api/prefs", json={"llm_endpoint": ""}).status_code == 200
    assert client.get("/api/prefs").json()["llm"]["endpoint"] == _ENV["endpoint"]
    srv._load_prefs()
    assert TestClient(srv.app).get("/api/prefs").json()["llm"]["endpoint"] == _ENV["endpoint"]


def test_malformed_saved_llm_does_not_crash(prefs_file):
    prefs_file.write_text(json.dumps({"llm": None}))
    srv._load_prefs()
    assert TestClient(srv.app).get("/api/prefs").json()["llm"] == _ENV
    prefs_file.write_text(json.dumps({"llm": {"endpoint": "   ", "model": 42}}))
    srv._load_prefs()
    assert TestClient(srv.app).get("/api/prefs").json()["llm"] == _ENV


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
