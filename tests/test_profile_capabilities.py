"""Guidance follows TVProfile capability fields, not the TV model (#894)."""
from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

import pytest

import calibrator.adb_control as adb_mod
from calcore.models import Measurement
from calibrator.guidance import gamma_recommendations
from calibrator.osd import translate_corrections
from calibrator.profiles import TV_PROFILES, TVProfile
from calibrator.session import SessionStore, session_view

R_GAIN = {"setting": "R-Gain", "menu": "", "from": 0, "to": 3, "reason": "Red is low"}


@pytest.fixture
def add_profile(monkeypatch):
    """Register a contributor-style TV based on the preset-only TCL profile."""

    def add(**fields) -> TVProfile:
        profile = replace(
            TV_PROFILES["tcl7105x"], name="Acme X1", short_name="acme_x1", **fields
        )
        monkeypatch.setitem(TV_PROFILES, "acme_x1", profile)
        return profile

    return add


def _gamma_view(tmp_path) -> dict:
    store = SessionStore(
        session_dir_getter=lambda: tmp_path,
        ttl_getter=lambda: timedelta(days=1),
        watched_session_id_getter=lambda: None,
    )
    sid = store.create_session("acme_x1")["id"]
    store.select_mode(sid, "SDR")
    session = store.get(sid)
    session["step"] = "gamma"
    return session_view(session)


def test_new_profile_defaults_to_presets_and_no_adb():
    assert TVProfile().gamma_point_control == ""
    assert TVProfile().supports_adb_cms is False


def test_only_the_u8g_declares_the_capabilities():
    assert [k for k, p in TV_PROFILES.items() if p.gamma_point_control] == ["u8g"]
    assert [k for k, p in TV_PROFILES.items() if p.supports_adb_cms] == ["u8g"]


def test_per_point_advice_uses_the_profile_names(add_profile):
    add_profile(gamma_point_control="Gamma Sliders", GAMMA_MENU_PATH="Settings → Gamma")
    recs = " ".join(gamma_recommendations([], 2.2, 100.0, "acme_x1"))
    assert "On the Acme X1, open Settings → Gamma" in recs
    assert "U8G" not in recs


@pytest.mark.parametrize("exponent,problem", [(1.6, "too bright"), (2.2, "close"), (2.8, "too dark")])
def test_measured_advice_uses_the_profile_names(add_profile, exponent, problem):
    add_profile(gamma_point_control="Gamma Sliders")
    code = 128
    pass_ = [Measurement(
        x=0.3127, y=0.3290, Y=100.0 * (code / 255) ** exponent, stimulus_rgb=(code,) * 3
    )]
    recs = gamma_recommendations(pass_, 2.2, 100.0, "acme_x1", "quick", "full")
    assert recs[0].startswith("Acme X1: ")
    assert problem in recs[0]
    assert "Gamma Sliders moves in 5-point" in recs[-1]


@pytest.mark.parametrize("tv_key", ["acme_x1", None, "unknown"])
def test_no_per_point_advice_without_the_capability(add_profile, tv_key):
    add_profile()
    recs = " ".join(gamma_recommendations([], 2.2, 100.0, tv_key))
    assert "On the" not in recs


@pytest.mark.parametrize("point_control,expected", [
    ("Gamma Sliders", "per_point_gamma_control_plan"),
    ("", "preset_gamma_control_plan"),
])
def test_session_view_picks_the_plan_from_the_profile(
    add_profile, monkeypatch, tmp_path, point_control, expected
):
    add_profile(gamma_point_control=point_control)
    for name in ("per_point_gamma_control_plan", "preset_gamma_control_plan"):
        monkeypatch.setattr(
            f"calibrator.session.{name}", lambda *a, _name=name, **k: [{"control": _name}]
        )
    view = _gamma_view(tmp_path)
    assert expected in str(view)
    other = {"per_point_gamma_control_plan", "preset_gamma_control_plan"} - {expected}
    assert other.pop() not in str(view)


@pytest.mark.parametrize("supported", [True, False])
def test_osd_adb_hint_follows_the_profile(add_profile, supported):
    profile = add_profile(supports_adb_cms=supported)
    assert translate_corrections([R_GAIN], profile).uses_adb is supported


def test_dex_path_can_be_configured(monkeypatch, tmp_path):
    dex = tmp_path / "cms_tool.dex"
    dex.write_bytes(b"dex")
    monkeypatch.setenv("TVCAL_CMS_TOOL_DEX", str(dex))
    with patch.object(adb_mod.subprocess, "run") as run:
        run.return_value.returncode = 0
        assert adb_mod.push_cms_tool()["ok"] is True
    assert run.call_args.args[0] == ["adb", "push", str(dex), adb_mod.CMS_TOOL_DEVICE_PATH]


def test_missing_dex_names_the_setting(monkeypatch, tmp_path):
    monkeypatch.setenv("TVCAL_CMS_TOOL_DEX", str(tmp_path / "missing.dex"))
    with patch.object(adb_mod.subprocess, "run") as run:
        result = adb_mod.push_cms_tool()
    run.assert_not_called()
    assert result["ok"] is False
    assert "TVCAL_CMS_TOOL_DEX" in result["stderr"]


def test_blank_dex_setting_keeps_the_default(monkeypatch):
    monkeypatch.setenv("TVCAL_CMS_TOOL_DEX", " ")
    assert adb_mod._local_dex() == adb_mod._LOCAL_DEX
