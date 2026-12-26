"""Static guards for docker-compose.yml and litellm_config.yaml (issue #770)."""

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def services():
    return yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["services"]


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
