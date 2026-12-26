"""Static guards for docker-compose.yml and litellm_config.yaml (issues #770, #834)."""

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent

STATE_PATHS = {
    "/app/.sessions": "calcore-sessions",
    "/app/.prefs": "calcore-prefs",
    "/app/.calibration-history": "calcore-history",
}


@pytest.fixture(scope="module")
def compose():
    return yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def services(compose):
    return compose["services"]


def test_litellm_image_is_official_and_pinned(services):
    assert re.fullmatch(r"ghcr\.io/berriai/litellm:v\d+\.\d+\.\d+", services["litellm"]["image"])


@pytest.mark.parametrize(
    ("service", "url"),
    [
        ("calcore-server", "http://127.0.0.1:8000/api/profiles"),
        ("litellm", "http://127.0.0.1:4000/health/liveliness"),
    ],
)
def test_healthcheck_uses_python_not_curl(services, service, url):
    """Neither image ships curl, so the probe must run on the bundled Python."""
    kind, interpreter, flag, code = services[service]["healthcheck"]["test"]
    assert (kind, flag) == ("CMD", "-c")
    assert interpreter in {"python", "python3"}
    assert url in code
    compile(code, service, "exec")


def test_app_does_not_wait_for_optional_llm(services):
    assert "litellm" not in services["calcore-server"].get("depends_on", {})


def test_litellm_port_is_loopback_only(services):
    assert services["litellm"]["ports"] == ["127.0.0.1:4000:4000"]


def test_litellm_fallbacks_reference_known_models():
    """LiteLLM exits at startup unless each fallback is one {model: [fallbacks]} pair."""
    config = yaml.safe_load((ROOT / "litellm_config.yaml").read_text(encoding="utf-8"))
    models = {entry["model_name"] for entry in config["model_list"]}
    for entry in config["router_settings"]["fallbacks"]:
        assert len(entry) == 1
        for model, fallbacks in entry.items():
            assert {model, *fallbacks} <= models


def test_server_persists_state_via_named_volumes(services, compose):
    """Sessions, prefs and history each get a named volume at their real path (#834).

    A bind mount (starts with . or /) or a missing mount both lose state when
    the container is replaced, so only a declared named volume passes.
    """
    mounts = services["calcore-server"].get("volumes", [])
    declared = set(compose.get("volumes", {}))
    for path, volume in STATE_PATHS.items():
        targets = [m for m in mounts if m.split(":")[-1] == path]
        assert targets, f"calcore-server has no volume at {path}"
        parts = targets[0].split(":")
        source = parts[0]
        mode = parts[2] if len(parts) > 2 else ""
        assert not source.startswith((".", "/")), f"{path} must use a named volume, not a bind"
        assert source == volume, f"{path} must mount named volume {volume}"
        assert source in declared, f"volume {volume} is not declared in the top-level volumes"
        assert mode in ("", "rw"), f"{path} must be writable"


def test_unused_app_data_mount_is_gone(services, compose):
    """/app/data holds no app state; the mount and its declaration must be gone (#834)."""
    mounts = services["calcore-server"].get("volumes", [])
    assert not any(m.split(":")[-1] == "/app/data" for m in mounts)
    assert "calcore-data" not in compose.get("volumes", {})
