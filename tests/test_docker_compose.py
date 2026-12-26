"""Static guards for docker-compose.yml and litellm_config.yaml (issue #770)."""

import re
from pathlib import Path, PurePosixPath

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


def _env_dict(entries):
    """Parse a compose ``environment`` list of KEY=*** strings (or a YAML
    mapping) into a dict; bare passthrough entries without ``=`` are skipped."""
    if isinstance(entries, dict):
        return dict(entries)
    result = {}
    for entry in entries:
        if "=" in entry:
            key, _, value = entry.partition("=")
            result[key] = value
    return result


def test_zro_drops_volume_shared_by_server_and_samba(services):
    """calcore-server must see the same volume samba shares, or CSV auto-import
    can never start (issue #835)."""
    def mounts(service):
        result = {}
        for entry in services[service].get("volumes", []):
            parts = entry.split(":")
            source = parts[0]
            target = parts[1] if len(parts) >= 2 else parts[0]
            result[source] = target
        return result

    server_mounts = mounts("calcore-server")
    samba_mounts = mounts("samba")
    assert "calcore-zro" in samba_mounts
    assert server_mounts.get("calcore-zro") == "/data/zro-drops"


def test_watch_root_covers_zro_drops_mount(services):
    """WATCH_ROOT must contain the ZRO drops mount path, else /api/watch/config
    rejects the folder with 400 (issue #835)."""
    env = _env_dict(services["calcore-server"]["environment"])
    watch_root = env.get("WATCH_ROOT")
    assert watch_root, "calcore-server environment is missing WATCH_ROOT"
    mount_target = None
    for entry in services["calcore-server"].get("volumes", []):
        parts = entry.split(":")
        if parts[0] == "calcore-zro":
            mount_target = parts[1] if len(parts) >= 2 else parts[0]
            break
    assert mount_target is not None, "calcore-server has no calcore-zro volume mount"
    assert PurePosixPath(mount_target).is_relative_to(PurePosixPath(watch_root)), (
        f"ZRO drops mount target {mount_target!r} is not inside WATCH_ROOT "
        f"{watch_root!r}; /api/watch/config would reject it with 400"
    )


def test_unraid_template_sets_watch_root():
    """The Unraid template must ship WATCH_ROOT so the template alone produces a
    working watch folder (issue #835)."""
    import xml.etree.ElementTree as ET

    tree = ET.parse(ROOT / "unraid-template.xml")
    configs = {c.get("Target"): c for c in tree.getroot().findall("Config")}
    watch_root = configs.get("WATCH_ROOT")
    assert watch_root is not None, "unraid-template.xml has no WATCH_ROOT Config entry"
    assert watch_root.get("Type") == "Variable"
    zro = configs.get("/data/zro-drops")
    assert zro is not None, "unraid-template.xml has no ZRO Drops Share Config"
    zro_target = zro.get("Target")
    for label, value in (
        ("Default", watch_root.get("Default") or ""),
        ("text", (watch_root.text or "").strip()),
    ):
        assert value, f"unraid-template.xml WATCH_ROOT Config has empty {label}"
        assert PurePosixPath(zro_target).is_relative_to(PurePosixPath(value)), (
            f"ZRO Drops target {zro_target!r} is not inside WATCH_ROOT {label} "
            f"{value!r}; the app's relative_to check would reject it"
        )
