"""Scoring uses the measured reference white, not the configured peak (#723)."""
import json
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import server as server_module
from calcore.analysis import analyze
from calcore.eotf import pq_eotf
from calcore.models import AnalysisConfig, Patch
from calibrator import HDR10_TARGET, Measurement, SDR_TARGET
from calibrator.guidance import target_nits_for_colour, target_xy_for_colour
from calibrator.profiles import TV_PROFILES
from calibrator.quality import step_quality
from calibrator.reports import report_payload
from calibrator.session import (
    cms_patches,
    deserialize_session,
    reference_peak_nits,
    scoring_target,
    serialize_session,
    session_view,
)

TV = TV_PROFILES["u8g"]
WP = (0.3127, 0.3290)
COLOURS = ("Red", "Green", "Blue", "Cyan", "Magenta", "Yellow")


def _m(Y, rgb, label="", xy=WP, second=0):
    x, y = xy
    return Measurement(
        x=x, y=y, Y=Y, X=x / y * Y, Z=(1 - x - y) / y * Y,
        label=label, stimulus_rgb=rgb,
        timestamp=f"2026-01-01T00:00:{second:02d}",
    )


def _session(mode, step="gamma", **overrides):
    hdr = mode == "HDR10"
    data = {
        "id": "peak723", "tv_key": "u8g", "tv_name": "U8G", "step": step,
        "mode": mode,
        "signal_range": "full" if hdr else "limited",
        "code_scale": "10bit" if hdr else "8bit",
    }
    session = deserialize_session(data)
    session.update(overrides)
    return session


def _sdr_gray(pct, peak, second=0):
    code = round(16 + pct / 100 * 219)
    return _m(peak * ((code - 16) / 219) ** 2.2, (code,) * 3, f"{pct}% Gray", second=second)


def _hdr_gray(pct, peak, second=0):
    code = round(pct / 100 * 1023)
    return _m(min(pq_eotf(code / 1023), peak), (code,) * 3, f"{pct}% Gray", second=second)


def _ramp(point, peak):
    return [point(p, peak, i) for i, p in enumerate(range(0, 101, 10))]


def _hdr_cms(peak, scale=1.0):
    patches = cms_patches("full", "10bit")
    return [
        _m(
            scale * target_nits_for_colour(HDR10_TARGET, c) * peak / 1000.0,
            tuple(patches[c]), c, target_xy_for_colour(HDR10_TARGET, c), i,
        )
        for i, c in enumerate(COLOURS)
    ]


@pytest.mark.parametrize("peak", [115.0, 120.0, 125.0])
def test_sdr_accepted_peak_does_not_fail_gamma(peak):
    session = _session(
        "SDR", peak_luminance=peak,
        gamma_measurements=[_sdr_gray(p, peak, i) for i, p in enumerate((20, 40, 60, 80))],
    )
    gates = step_quality(session, TV)
    assert gates["luminance"]["passed"] is True
    assert gates["gamma"]["passed"] is True, gates["gamma"]

    data = session_view(session)["gamma_data"]
    assert len(data["control_plan"]) == 4
    assert {p["direction"] for p in data["control_plan"]} == {"hold"}
    assert all(m["delta_e"] < 0.5 for m in data["measurements"])


def test_real_gamma_error_still_fails_at_offset_peak():
    points = [_sdr_gray(p, 115.0, i) for i, p in enumerate((20, 40, 60, 80))]
    points[1].Y = 115.0 * 0.4**2.6
    session = _session("SDR", peak_luminance=115.0, gamma_measurements=points)
    assert step_quality(session, TV)["gamma"]["passed"] is False
    plan = {p["control"]: p for p in session_view(session)["gamma_data"]["control_plan"]}
    assert plan["40%"]["direction"] == "up"


def test_luminance_gate_stays_on_configured_target():
    gate = step_quality(_session("SDR", peak_luminance=100.0), TV)["luminance"]
    assert gate["passed"] is False
    assert "target 120" in gate["detail"]
    data = session_view(_session("SDR", step="luminance", peak_luminance=100.0))
    assert data["luminance_data"]["target_nits"] == 120.0
    assert data["target"]["peak_nits"] == 120.0


def test_white_balance_scored_against_measured_peak():
    wb = [_sdr_gray(80, 115.0, 0), _sdr_gray(30, 115.0, 1)]
    session = _session("SDR", step="white_balance", peak_luminance=115.0, wb_measurements=wb)
    assert step_quality(session, TV)["white_balance"]["score"] < 0.1
    assert session_view(session)["wb_data"]["gain_measurement"]["delta_e"] < 0.1


def test_hdr_clipped_panel_agrees_with_analyze():
    peak = 700.0
    ramp = _ramp(_hdr_gray, peak)
    session = _session(
        "HDR10", step="post_grayscale", peak_luminance=peak,
        pre_measurements=ramp, post_measurements=ramp,
    )
    report = report_payload(session)
    analysis = analyze(
        [
            Patch(
                label=m.label, r_target=m.stimulus_rgb[0], g_target=m.stimulus_rgb[1],
                b_target=m.stimulus_rgb[2], meas_xyz=(m.X, m.Y, m.Z), kind="grayscale",
            )
            for m in ramp
        ],
        AnalysisConfig(mode="hdr10", eotf="pq", target_space="bt2020"),
    )
    analysed_max = analysis.grayscale_max_de
    assert analysed_max < 0.5
    for phase in ("pre_cal", "post_cal"):
        assert report[phase]["max_de"] < 0.5
        assert report[phase]["max_de"] == pytest.approx(analysed_max, abs=0.2)
    assert report["target"]["peak_nits"] == 1000.0

    view = session_view(session)["grayscale_data"]["measurements"]
    assert max(m["delta_e"] for m in view) < 0.5


def test_hdr_cms_primaries_scaled_to_measured_peak_pass():
    session = _session(
        "HDR10", step="color_tuner", peak_luminance=700.0, cms_measurements=_hdr_cms(700.0)
    )
    assert step_quality(session, TV)["color_tuner"]["passed"] is True
    cms = session_view(session)["cms_data"]
    assert max(m["delta_e"] for m in cms["measurements"]) < 0.5
    assert {p["direction"] for p in cms["control_plan"]} == {"hold"}


def test_hdr_cms_genuinely_dim_primary_still_flagged():
    session = _session(
        "HDR10", step="color_tuner", peak_luminance=700.0,
        cms_measurements=_hdr_cms(700.0, scale=0.6),
    )
    assert max(m["delta_e"] for m in session_view(session)["cms_data"]["measurements"]) > 3
    assert session_view(session)["cms_data"]["latest_hint"]["brightness"]["action"] == (
        "Increase Brightness"
    )


@pytest.mark.parametrize(
    "mode,measured,expected",
    [
        ("SDR", 125.0, 125.0),
        ("HDR10", 700.0, 700.0),
        ("HDR10", 1400.0, 1000.0),  # PQ never exceeds the configured clip
        ("SDR", 0.0, 120.0),
        ("SDR", None, 120.0),
        ("SDR", 0.5, 120.0),
        ("SDR", 5000.0, 120.0),
        ("SDR", float("nan"), 120.0),
        ("SDR", float("inf"), 120.0),
    ],
)
def test_reference_peak_from_luminance_step(mode, measured, expected):
    target = HDR10_TARGET if mode == "HDR10" else SDR_TARGET
    assert reference_peak_nits(_session(mode, peak_luminance=measured), target) == expected


def test_scoring_target_is_unchanged_without_measurement():
    assert scoring_target(_session("SDR"), SDR_TARGET) is SDR_TARGET


def test_ramp_white_wins_over_luminance_step():
    session = _session("SDR", peak_luminance=118.0)
    ramp = _ramp(_sdr_gray, 110.0)
    assert reference_peak_nits(session, SDR_TARGET, ramp) == pytest.approx(110.0)
    # No 100% patch: a partial ramp says nothing about peak.
    assert reference_peak_nits(session, SDR_TARGET, ramp[:-1]) == 118.0
    # The pre-cal ramp predates the backlight adjustment.
    assert (
        reference_peak_nits(session, SDR_TARGET, ramp[:-1], use_luminance_step=False) == 120.0
    )


def test_ramp_with_dimmed_white_uses_brightest_gray():
    ramp = _ramp(_sdr_gray, 120.0)
    ramp[-1].Y = 60.0
    assert reference_peak_nits(_session("SDR"), SDR_TARGET, ramp) == ramp[-2].Y


def test_ramp_ignores_non_finite_and_coloured_patches():
    ramp = _ramp(_sdr_gray, 110.0)
    ramp[3].Y = float("nan")
    ramp.append(_m(400.0, (235, 235, 16), "Yellow"))
    assert reference_peak_nits(_session("SDR"), SDR_TARGET, ramp) == pytest.approx(110.0)


def test_report_and_view_survive_reload():
    ramp = _ramp(_hdr_gray, 700.0)
    session = _session("HDR10", step="report", peak_luminance=700.0, post_measurements=ramp)
    reloaded = deserialize_session(json.loads(json.dumps(serialize_session(session))))
    assert report_payload(reloaded) == report_payload(session)


def test_autocal_run_uses_measured_peak():
    client = TestClient(server_module.app)
    sid = client.post("/api/session", json={"tv_key": "u8g"}).json()["id"]
    try:
        client.post(f"/api/session/{sid}/mode", json={"mode": "HDR10"})
        server_module.store.get(sid)["peak_luminance"] = 700.0
        with (
            patch("server.AutocalLoop", wraps=server_module.AutocalLoop) as loop,
            patch("server.threading.Thread"),
        ):
            resp = client.post(f"/api/session/{sid}/autocal/run", json={"colours": ["Red"]})
        assert resp.status_code == 200
        assert loop.call_args.args[2].peak_luminance_nits == 700.0
    finally:
        server_module._autocal_loops.pop(sid, None)
        client.delete(f"/api/session/{sid}")


@pytest.mark.parametrize("bad_white", [0.0, -1.0, 0.5])
def test_ramp_with_invalid_white_is_not_trusted(bad_white):
    ramp = _ramp(_sdr_gray, 120.0)
    ramp[-1].Y = bad_white
    assert reference_peak_nits(_session("SDR", peak_luminance=118.0), SDR_TARGET, ramp) == 118.0
    assert reference_peak_nits(_session("SDR"), SDR_TARGET, ramp) == 120.0


def test_report_scores_each_ramp_against_its_own_peak():
    session = _session(
        "SDR", step="report", peak_luminance=120.0,
        pre_measurements=_ramp(_sdr_gray, 150.0),
        post_measurements=_ramp(_sdr_gray, 120.0),
    )
    report = report_payload(session)
    assert report["pre_cal"]["max_de"] < 0.1
    assert report["post_cal"]["max_de"] < 0.1


def test_hdr_gamma_knee_uses_measured_peak():
    """75% PQ is ~983 nits: reachable at 1000, inside tone mapping at 700."""
    session = _session(
        "HDR10", peak_luminance=700.0, gamma_workflow="fine",
        gamma_measurements=[_hdr_gray(75, 700.0)],
    )
    (point,) = session_view(session)["gamma_data"]["control_plan"]
    assert point["direction"] == "hold"
    assert "tone-mapping region" in point["summary"]


@pytest.mark.parametrize(
    "step,expected",
    [
        ("pre_grayscale", 650.0),
        ("luminance", 1000.0),
        ("gamma", 700.0),
        ("color_tuner", 700.0),
        ("post_grayscale", 680.0),
    ],
)
def test_pass_decision_sends_the_peak_used_for_scoring(step, expected):
    client = TestClient(server_module.app)
    sid = client.post("/api/session", json={"tv_key": "u8g"}).json()["id"]
    try:
        client.post(f"/api/session/{sid}/mode", json={"mode": "HDR10"})
        server_module.store.get(sid).update(
            step=step, signal_range="full", code_scale="10bit", peak_luminance=700.0,
            pre_measurements=_ramp(_hdr_gray, 650.0),
            post_measurements=_ramp(_hdr_gray, 680.0),
            llm_config={"endpoint": "http://llm.invalid", "model": "m"},
        )
        with patch("server._query_pass_decision", return_value=None) as query:
            resp = client.post(f"/api/session/{sid}/pass-decision", json={"measurements": []})
        assert resp.status_code == 200
        assert query.call_args.kwargs["target_peak_nits"] == expected
    finally:
        client.delete(f"/api/session/{sid}")
