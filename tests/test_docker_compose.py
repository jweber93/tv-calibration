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


@pytest.mark.parametrize("name", ["ZRO_BRIDGE_URL", "DOGEGEN_PATH", "DOGEGEN_AGENT_URL"])
def test_hardware_env_entries_use_compose_substitution(services, name):
    """Issue #836: shell/.env values must reach the container, not be pinned empty."""
    env = dict(
        entry.split("=", 1) for entry in services["calcore-server"]["environment"]
    )
    assert env[name] == f"${{{name}:-}}"


def test_litellm_fallbacks_reference_known_models():
    """LiteLLM exits at startup unless each fallback is one {model: [fallbacks]} pair."""
    config = yaml.safe_load((ROOT / "litellm_config.yaml").read_text(encoding="utf-8"))
    models = {entry["model_name"] for entry in config["model_list"]}
    for entry in config["router_settings"]["fallbacks"]:
        assert len(entry) == 1
        for model, fallbacks in entry.items():
            assert {model, *fallbacks} <= models


def parse_mount(entry):
    """Split a short-syntax volume entry into (source, target, mode)."""
    parts = entry.split(":")
    target = parts[1] if len(parts) >= 2 else parts[0]
    mode = parts[2] if len(parts) == 3 else ""
    return parts[0], target, mode


def test_parse_mount_handles_mode_suffix():
    assert parse_mount("calcore-sessions:/app/.sessions") == ("calcore-sessions", "/app/.sessions", "")
    assert parse_mount("calcore-sessions:/app/.sessions:rw") == ("calcore-sessions", "/app/.sessions", "rw")


def test_server_persists_state_via_named_volumes(services, compose):
    """Sessions, prefs and history each get a named volume at their real path (#834).

    A bind mount also preserves state (it lives on the host), but the shipped
    Compose file must not depend on host paths, so only a declared named
    volume passes here; missing mounts and anonymous volumes are what lose
    state when the container is replaced.
    """
    mounts = services["calcore-server"].get("volumes", [])
    declared = set(compose.get("volumes", {}))
    for path, volume in STATE_PATHS.items():
        targets = [parsed for parsed in map(parse_mount, mounts) if parsed[1] == path]
        assert targets, f"calcore-server has no volume at {path}"
        source, _, mode = targets[0]
        assert not source.startswith((".", "/")), f"{path} must use a named volume, not a bind"
        assert source == volume, f"{path} must mount named volume {volume}"
        assert source in declared, f"volume {volume} is not declared in the top-level volumes"
        assert mode in ("", "rw"), f"{path} must be writable"


def test_unused_app_data_mount_is_gone(services, compose):
    """/app/data holds no app state; the mount and its declaration must be gone (#834)."""
    mounts = services["calcore-server"].get("volumes", [])
    assert not any(parse_mount(m)[1] == "/app/data" for m in mounts)
    assert "calcore-data" not in compose.get("volumes", {})
