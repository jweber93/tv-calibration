"""Regression tests for BT.1886 black-floor consistency across scoring and guidance (#724).

Issue #637 wired ``measured_black_nits(session)`` into the gamma quality gate
only.  ``m_to_dict``, gamma recommendations, and gamma control plans kept using
a through-origin power law, so a panel tracking BT.1886 perfectly at 0.05–0.10
nits black passed the gamma gate while the table reported low effective gamma,
ΔE > 2, and the control plan advised lowering 20%/40%/60% controls.

Expected luminances in these tests are computed directly from the ITU-R BT.1886
equation rather than importing ``calcore.eotf.bt1886_eotf``.
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from calcore.eotf import bt1886_gamma_from_luminance, pq_eotf
from calcore.models import CalMode, CalibrationTarget
from calibrator import HDR10_TARGET, Measurement, SDR_TARGET
from calibrator.guidance import (
    FINE_GAMMA_TRACKING_LEVELS,
    GAMMA_TRACKING_LEVELS,
    gamma_recommendations,
    preset_gamma_control_plan,
    per_point_gamma_control_plan,
)
from calibrator.profiles import TV_PROFILES
from calibrator.quality import step_quality
from calibrator.reports import report_payload
from calibrator.session import (
    deserialize_session,
    m_to_dict,
    measured_black_nits,
    session_view,
)
from calibrator.utils import eotf_from_luminance, gamma_from_luminance

U8G = TV_PROFILES["u8g"]
TCL = TV_PROFILES["tcl7105x"]
D65 = (0.3127, 0.3290)
PEAK_SDR = 120.0
GAMMA_SDR = 2.2


def _independent_bt1886_nits(v: float, lw: float, lb: float, gamma: float = 2.2) -> float:
    """ITU-R BT.1886 EOTF computed independently: L = a * max(V + b, 0)^gamma."""
    v = max(0.0, min(1.0, v))
    if lb <= 0.0:
        return lw * (v**gamma)
    lw_inv = lw ** (1.0 / gamma)
    lb_inv = lb ** (1.0 / gamma)
    span = lw_inv - lb_inv
    a = span**gamma
    b = lb_inv / span
    return a * (max(v + b, 0.0) ** gamma)


def _limited_code(pct: float) -> int:
    return round(16 + (pct / 100.0) * (235 - 16))


def _bt1886_gray(
    pct: float,
    black_nits: float,
    *,
    peak_nits: float = PEAK_SDR,
    gamma: float = GAMMA_SDR,
    label: str | None = None,
    use_code_norm: bool = True,
    second: int = 0,
) -> Measurement:
    code = _limited_code(pct)
    v = (code - 16) / 219.0 if use_code_norm else pct / 100.0
    y_nits = _independent_bt1886_nits(v, peak_nits, black_nits, gamma)
    x, y = D65
    return Measurement(
        x=x,
        y=y,
        Y=y_nits,
        X=x / y * y_nits,
        Z=(1.0 - x - y) / y * y_nits,
        label=label if label is not None else f"{pct}% Gray",
        stimulus_rgb=(code, code, code),
        timestamp=f"2026-01-01T00:00:{second:02d}",
    )


def _sdr_session(
    *,
    tv_key: str = "u8g",
    step: str = "gamma",
    peak_luminance: float = PEAK_SDR,
    black_nits: float | None = None,
    use_code_norm: bool = True,
    **overrides,
):
    data = {
        "id": "black724",
        "tv_key": tv_key,
        "tv_name": TV_PROFILES[tv_key].name,
        "step": step,
        "mode": "SDR",
        "signal_range": "limited",
        "code_scale": "8bit",
        "peak_luminance": peak_luminance,
    }
    session = deserialize_session(data)
    if black_nits is not None:
        session["pre_measurements"] = [
            _bt1886_gray(
                p,
                black_nits,
                peak_nits=peak_luminance,
                use_code_norm=use_code_norm,
                second=i,
            )
            for i, p in enumerate(range(0, 101, 10))
        ]
    session.update(overrides)
    return session


# ── Issue #724 core scenario: perfect BT.1886 panel at 0.05 & 0.10 nits ───────


class TestPerfectBT1886PanelAtRealisticBlackFloor:
    @pytest.mark.parametrize("black_nits", [0.05, 0.10])
    @pytest.mark.parametrize("use_code_norm", [True, False])
    def test_u8g_gamma_view_matches_passing_gate(self, black_nits, use_code_norm):
        """A perfect BT.1886 panel at 0.05 or 0.10 nits black must report
        effective_gamma within 0.05 of 2.2, ΔE < 0.5, all Leave/hold controls,
        and no 'too bright' recommendations on the gamma step."""
        gamma_meas = [
            _bt1886_gray(
                p,
                black_nits,
                label=f"Gamma {p}%",
                use_code_norm=use_code_norm,
                second=i,
            )
            for i, p in enumerate(GAMMA_TRACKING_LEVELS)
        ]
        session = _sdr_session(
            black_nits=black_nits,
            use_code_norm=use_code_norm,
            gamma_measurements=gamma_meas,
        )

        view = session_view(session)
        gate = view["quality_gates"]["gamma"]
        gamma_data = view["gamma_data"]

        assert gate["passed"] is True, gate
        assert len(gamma_data["measurements"]) == 4
        for item in gamma_data["measurements"]:
            assert item["effective_gamma"] == pytest.approx(GAMMA_SDR, abs=0.05), item
            assert item["delta_e"] < 0.5, item

        plan = gamma_data["control_plan"]
        assert [p["control"] for p in plan] == ["20%", "40%", "60%", "80%"]
        for entry in plan:
            assert entry["direction"] == "hold", entry
            assert entry["amount"] == 0, entry
            assert entry["summary"].startswith("Leave "), entry
            assert entry["effective_gamma"] == pytest.approx(GAMMA_SDR, abs=0.05), entry

        joined_recs = " ".join(gamma_data["recommendations"]).lower()
        assert "overall gamma is close" in joined_recs
        assert "too bright" not in joined_recs
        assert "too dark" not in joined_recs

    @pytest.mark.parametrize("black_nits", [0.05, 0.10])
    def test_preset_tv_gamma_view_holds_preset(self, black_nits):
        """Non-U8G preset TVs also consume the black floor for plans & recs."""
        gamma_meas = [
            _bt1886_gray(p, black_nits, label=f"Gamma {p}%", second=i)
            for i, p in enumerate(GAMMA_TRACKING_LEVELS)
        ]
        session = _sdr_session(
            tv_key="tcl7105x",
            black_nits=black_nits,
            gamma_measurements=gamma_meas,
        )

        view = session_view(session)
        assert view["quality_gates"]["gamma"]["passed"] is True
        plan = view["gamma_data"]["control_plan"]
        assert len(plan) == 1
        assert plan[0]["direction"] == "hold", plan
        assert "Keep current gamma preset" in plan[0]["summary"]

        joined_recs = " ".join(view["gamma_data"]["recommendations"]).lower()
        assert "overall gamma is close" in joined_recs
        assert "too bright" not in joined_recs

    def test_zero_black_compatibility(self):
        """Zero black floor (measured 0.0 or absent) preserves existing behavior."""
        gamma_meas = [
            _bt1886_gray(p, 0.0, label=f"Gamma {p}%", second=i)
            for i, p in enumerate(GAMMA_TRACKING_LEVELS)
        ]
        for with_pre_black in (True, False):
            session = _sdr_session(
                black_nits=0.0 if with_pre_black else None,
                gamma_measurements=gamma_meas,
            )
            view = session_view(session)
            assert view["quality_gates"]["gamma"]["passed"] is True
            for item in view["gamma_data"]["measurements"]:
                assert item["effective_gamma"] == pytest.approx(GAMMA_SDR, abs=0.05)
                assert item["delta_e"] < 0.5
            for entry in view["gamma_data"]["control_plan"]:
                assert entry["direction"] == "hold"
                assert entry["summary"].startswith("Leave ")

        # Omitting black_nits in m_to_dict matches explicit black_nits=0.0.
        for m in gamma_meas:
            assert m_to_dict(m, SDR_TARGET, "limited", "8bit") == m_to_dict(
                m, SDR_TARGET, "limited", "8bit", black_nits=0.0
            )

    def test_real_gamma_error_still_flagged_with_black_floor(self):
        """Accounting for the black floor must not mask a real gamma error."""
        black_nits = 0.10
        gamma_meas = [
            _bt1886_gray(p, black_nits, label=f"Gamma {p}%", second=i)
            for i, p in enumerate(GAMMA_TRACKING_LEVELS)
        ]
        # Make 40% genuinely too dark (gamma 2.6 at the same 0.10-nit floor).
        gamma_meas[1] = _bt1886_gray(40, black_nits, gamma=2.6, label="Gamma 40%", second=1)
        session = _sdr_session(black_nits=black_nits, gamma_measurements=gamma_meas)

        view = session_view(session)
        assert view["quality_gates"]["gamma"]["passed"] is False
        plan = {p["control"]: p for p in view["gamma_data"]["control_plan"]}
        assert plan["40%"]["direction"] == "up"
        assert plan["20%"]["direction"] == "hold"
        assert plan["60%"]["direction"] == "hold"
        assert plan["80%"]["direction"] == "hold"


# ── m_to_dict unit behavior across EOTFs ──────────────────────────────────────


class TestMToDictBlackNits:
    @pytest.mark.parametrize("black_nits", [0.05, 0.10])
    def test_bt1886_target_uses_black_floor_for_ref_y_and_gamma(self, black_nits):
        m_20 = _bt1886_gray(20, black_nits, label="Gamma 20%")
        scored = m_to_dict(m_20, SDR_TARGET, "limited", "8bit", black_nits=black_nits)
        assert scored["effective_gamma"] == pytest.approx(GAMMA_SDR, abs=0.05)
        assert scored["delta_e"] < 0.5

        # The 0% black patch itself matches bt1886_eotf(0, peak, lb, gamma) == lb.
        m_0 = _bt1886_gray(0, black_nits, label="0% Gray")
        scored_0 = m_to_dict(m_0, SDR_TARGET, "limited", "8bit", black_nits=black_nits)
        assert scored_0["delta_e"] < 0.1
        assert scored_0["effective_gamma"] is None

    def test_non_bt1886_power_law_target_keeps_through_origin_ref_y(self):
        """Pure power-law targets (eotf != BT.1886) keep through-origin ref_Y,
        while still passing black_nits to effective_gamma."""
        power_target = CalibrationTarget(
            mode=CalMode.SDR,
            gamma=GAMMA_SDR,
            peak_luminance_nits=PEAK_SDR,
            gamut="bt709",
            eotf="gamma",
        )
        m_power = _bt1886_gray(20, 0.0, label="Gamma 20%")
        scored_power = m_to_dict(m_power, power_target, "limited", "8bit", black_nits=0.10)
        assert scored_power["delta_e"] < 0.1

        m_lifted = _bt1886_gray(20, 0.10, label="Gamma 20%")
        scored_lifted = m_to_dict(m_lifted, power_target, "limited", "8bit", black_nits=0.10)
        assert scored_lifted["delta_e"] > 2.0
        assert scored_lifted["effective_gamma"] == pytest.approx(GAMMA_SDR, abs=0.05)

    def test_pq_target_ignores_black_nits_and_preserves_absolute_nits(self):
        """HDR10/PQ scoring stays on absolute ST.2084 nits regardless of black_nits."""
        code_50 = round(0.50 * 1023)
        y_50 = pq_eotf(code_50 / 1023.0)
        m = Measurement(
            x=D65[0],
            y=D65[1],
            Y=y_50,
            X=D65[0] / D65[1] * y_50,
            Z=(1.0 - D65[0] - D65[1]) / D65[1] * y_50,
            label="50% Gray",
            stimulus_rgb=(code_50, code_50, code_50),
            timestamp="2026-01-01T00:00:00",
        )
        without_floor = m_to_dict(m, HDR10_TARGET, "full", "10bit")
        with_floor = m_to_dict(m, HDR10_TARGET, "full", "10bit", black_nits=0.10)
        assert with_floor == without_floor
        assert with_floor["effective_gamma"] == pytest.approx(1.0, abs=0.05)
        assert with_floor["delta_e"] < 0.5

    def test_non_finite_or_negative_black_nits_falls_back_to_zero(self):
        m = _bt1886_gray(20, 0.0, label="Gamma 20%")
        baseline = m_to_dict(m, SDR_TARGET, "limited", "8bit", black_nits=0.0)
        for bad_floor in (-0.5, float("nan"), float("inf"), float("-inf")):
            assert m_to_dict(m, SDR_TARGET, "limited", "8bit", black_nits=bad_floor) == baseline


# ── Direct guidance helpers and sibling callers ───────────────────────────────


class TestGuidanceAndSiblingCallers:
    @pytest.mark.parametrize("black_nits", [0.05, 0.10])
    def test_direct_guidance_helpers_accept_black_nits(self, black_nits):
        meas = [
            _bt1886_gray(p, black_nits, label=f"Gamma {p}%", second=i)
            for i, p in enumerate(GAMMA_TRACKING_LEVELS)
        ]

        u8g_plan = per_point_gamma_control_plan(
            meas,
            GAMMA_SDR,
            PEAK_SDR,
            "limited",
            "8bit",
            GAMMA_TRACKING_LEVELS,
            "BT.1886",
            black_nits=black_nits,
        )
        assert all(p["direction"] == "hold" and p["summary"].startswith("Leave ") for p in u8g_plan)
        assert all(p["effective_gamma"] == pytest.approx(GAMMA_SDR, abs=0.05) for p in u8g_plan)

        preset_plan = preset_gamma_control_plan(
            meas,
            GAMMA_SDR,
            PEAK_SDR,
            "limited",
            "8bit",
            GAMMA_TRACKING_LEVELS,
            "BT.1886",
            black_nits=black_nits,
        )
        assert len(preset_plan) == 1
        assert preset_plan[0]["direction"] == "hold"

        recs = gamma_recommendations(
            meas,
            GAMMA_SDR,
            PEAK_SDR,
            "u8g",
            "quick",
            "limited",
            "8bit",
            GAMMA_TRACKING_LEVELS,
            "BT.1886",
            black_nits=black_nits,
        )
        joined = " ".join(recs).lower()
        assert "overall gamma is close" in joined
        assert "too bright" not in joined

    def test_measured_black_nits_computed_once_per_session_view(self):
        session = _sdr_session(
            black_nits=0.05,
            gamma_measurements=[
                _bt1886_gray(p, 0.05, label=f"Gamma {p}%", second=i)
                for i, p in enumerate(GAMMA_TRACKING_LEVELS)
            ],
        )
        with patch(
            "calibrator.session.measured_black_nits", wraps=measured_black_nits
        ) as spy_session, patch(
            "calibrator.quality.measured_black_nits", wraps=measured_black_nits
        ) as spy_quality:
            session_view(session)
        assert spy_session.call_count == 1
        assert spy_quality.call_count == 0

    @pytest.mark.parametrize("black_nits", [0.05, 0.10])
    def test_grayscale_wb_and_report_callers_use_black_floor(self, black_nits):
        """Pre/post grayscale views, white-balance gate/view, and report_payload
        all score against the same black floor."""
        ramp = [
            _bt1886_gray(p, black_nits, second=i) for i, p in enumerate(range(0, 101, 10))
        ]
        wb = [
            _bt1886_gray(80, black_nits, label="80% Gray", second=0),
            _bt1886_gray(30, black_nits, label="30% Gray", second=1),
        ]
        gamma_meas = [
            _bt1886_gray(p, black_nits, label=f"Gamma {p}%", second=i)
            for i, p in enumerate(GAMMA_TRACKING_LEVELS)
        ]

        session = _sdr_session(
            step="pre_grayscale",
            pre_measurements=ramp,
            post_measurements=ramp,
            wb_measurements=wb,
            gamma_measurements=gamma_meas,
        )

        # Pre/post grayscale views
        for step in ("pre_grayscale", "post_grayscale"):
            session["step"] = step
            g_items = session_view(session)["grayscale_data"]["measurements"]
            assert len(g_items) == 11
            for item in g_items:
                assert item["delta_e"] < 0.5, (step, item)
                if 0 < item["stimulus_pct"] < 100:
                    assert item["effective_gamma"] == pytest.approx(GAMMA_SDR, abs=0.05), item

        # White-balance gate and view
        session["step"] = "white_balance"
        wb_view = session_view(session)
        assert wb_view["quality_gates"]["white_balance"]["passed"] is True
        assert wb_view["wb_data"]["gain_measurement"]["delta_e"] < 0.5
        assert wb_view["wb_data"]["offset_measurement"]["delta_e"] < 0.5

        # Report payload
        report = report_payload(session)
        assert report["pre_cal"]["max_de"] < 0.5
        assert report["post_cal"]["max_de"] < 0.5
        assert report["white_balance"]["max_de"] < 0.5
        assert report["gamma"]["avg_gamma"] == pytest.approx(GAMMA_SDR, abs=0.05)
        for item in report["gamma_measurements"]:
            assert item["effective_gamma"] == pytest.approx(GAMMA_SDR, abs=0.05)
            assert item["delta_e"] < 0.5

    def test_composes_with_measured_peak_scoring_723(self):
        """Measured peak (#723) and measured black floor (#724) compose cleanly."""
        measured_peak = 115.0  # within 5% of 120-nit configured SDR peak
        black_nits = 0.10
        gamma_meas = [
            _bt1886_gray(p, black_nits, peak_nits=measured_peak, label=f"Gamma {p}%", second=i)
            for i, p in enumerate(GAMMA_TRACKING_LEVELS)
        ]
        session = _sdr_session(
            peak_luminance=measured_peak,
            black_nits=black_nits,
            gamma_measurements=gamma_meas,
        )

        gates = step_quality(session, U8G)
        assert gates["luminance"]["passed"] is True
        assert gates["gamma"]["passed"] is True

        gamma_data = session_view(session)["gamma_data"]
        for item in gamma_data["measurements"]:
            assert item["effective_gamma"] == pytest.approx(GAMMA_SDR, abs=0.05)
            assert item["delta_e"] < 0.5
        assert all(
            entry["direction"] == "hold" and entry["summary"].startswith("Leave ")
            for entry in gamma_data["control_plan"]
        )

    def test_measured_black_nits_ignores_non_finite_and_non_gray_readings(self):
        """Non-finite Y or non-grayscale patches must not poison measured_black_nits."""
        bad_inf = Measurement(
            x=D65[0], y=D65[1], Y=float("inf"), label="0% Gray", stimulus_rgb=(16, 16, 16)
        )
        bad_nan = Measurement(
            x=D65[0], y=D65[1], Y=float("nan"), label="0% Gray", stimulus_rgb=(16, 16, 16)
        )
        green_patch = Measurement(
            x=0.30, y=0.60, Y=0.02, label="Green 100%", stimulus_rgb=(16, 235, 16)
        )
        assert measured_black_nits(_sdr_session(pre_measurements=[bad_inf])) == 0.0
        assert measured_black_nits(_sdr_session(pre_measurements=[bad_nan])) == 0.0
        assert measured_black_nits(_sdr_session(pre_measurements=[green_patch])) == 0.0


# ── Crushed shadow readings at or below measured black floor (#724 review) ───


def _gray_at_nits(pct: float, y_nits: float, *, label: str, second: int = 0) -> Measurement:
    code = _limited_code(pct)
    x, y = D65
    return Measurement(
        x=x,
        y=y,
        Y=y_nits,
        X=x / y * y_nits,
        Z=(1.0 - x - y) / y * y_nits,
        label=label,
        stimulus_rgb=(code, code, code),
        timestamp=f"2026-01-01T00:00:{second:02d}",
    )


class TestCrushedShadowGammaFloor:
    @pytest.mark.parametrize("measured_nits", [0.101, 0.100, 0.099])
    def test_gamma_from_luminance_boundary_around_floor(self, measured_nits):
        """A valid crushed shadow at or below the black floor reports the same
        8.0 upper bound as a reading just above the floor."""
        assert gamma_from_luminance(measured_nits, PEAK_SDR, 5.0, black_nits=0.10) == pytest.approx(
            8.0
        )

    @pytest.mark.parametrize(
        ("measured_nits", "stimulus_pct", "black_nits"),
        [
            (0.101, 5.0, 0.10),
            (0.25, 5.0, 0.10),
            (0.50, 5.0, 0.10),
            (0.001, 5.0, 0.0001),
            (1.0, 20.0, 0.10),
        ],
    )
    def test_readings_above_floor_retain_bisection_result(
        self, measured_nits, stimulus_pct, black_nits
    ):
        expected = bt1886_gamma_from_luminance(
            measured_nits, PEAK_SDR, stimulus_pct / 100.0, black_nits
        )
        assert expected is not None
        assert gamma_from_luminance(
            measured_nits, PEAK_SDR, stimulus_pct, black_nits=black_nits
        ) == pytest.approx(expected, abs=1e-9)

    def test_invalid_and_out_of_range_inputs_still_return_none(self):
        # Zero and negative readings remain invalid even with a black floor.
        assert gamma_from_luminance(0.0, PEAK_SDR, 5.0, black_nits=0.10) is None
        assert gamma_from_luminance(-0.01, PEAK_SDR, 5.0, black_nits=0.10) is None

        # Non-finite inputs remain invalid.
        for bad in (float("nan"), float("inf"), float("-inf")):
            assert gamma_from_luminance(bad, PEAK_SDR, 5.0, black_nits=0.10) is None
            assert gamma_from_luminance(0.10, bad, 5.0, black_nits=0.10) is None
            assert gamma_from_luminance(0.10, PEAK_SDR, bad, black_nits=0.10) is None

        # Above-peak readings still return None, even if floor is degenerate.
        assert gamma_from_luminance(PEAK_SDR + 1.0, PEAK_SDR, 50.0, black_nits=0.10) is None
        assert gamma_from_luminance(PEAK_SDR + 1.0, PEAK_SDR, 50.0, black_nits=PEAK_SDR + 10.0) is None

        # Degenerate black floor >= peak must not treat midtones as crushed shadows.
        assert gamma_from_luminance(50.0, PEAK_SDR, 50.0, black_nits=PEAK_SDR) is None
        assert gamma_from_luminance(50.0, PEAK_SDR, 50.0, black_nits=PEAK_SDR + 10.0) is None

        # Endpoints 0% and 100% still return None.
        assert gamma_from_luminance(0.10, PEAK_SDR, 0.0, black_nits=0.10) is None
        assert gamma_from_luminance(0.10, PEAK_SDR, 100.0, black_nits=0.10) is None

    def test_pq_eotf_unaffected_by_crushed_shadow_guard(self):
        """PQ absolute-nits tracking must ignore black_nits even when Y <= black_nits."""
        without_floor = eotf_from_luminance(0.099, 1000.0, 5.0, "PQ (ST.2084)", black_nits=0.0)
        with_floor = eotf_from_luminance(0.099, 1000.0, 5.0, "PQ (ST.2084)", black_nits=0.10)
        assert with_floor is not None
        assert with_floor == pytest.approx(without_floor, abs=1e-9)
        assert with_floor != pytest.approx(8.0)

    @pytest.mark.parametrize("y_5pct", [0.101, 0.100, 0.099])
    def test_fine_5pct_crushed_shadow_produces_raise_advice_and_fails_gate(self, y_5pct):
        """With black floor 0.1 nits and a 5% BT.1886 stimulus, Y=0.101, 0.100,
        and 0.099 must all keep the 5% plan entry as 'Raise 5% by 5', report
        effective_gamma 8.0, flag too-dark recommendations, and fail the gate."""
        black_nits = 0.10
        gamma_meas = [
            _gray_at_nits(5, y_5pct, label="Gamma 5%", second=0),
            *[
                _bt1886_gray(p, black_nits, label=f"Gamma {p}%", second=i)
                for i, p in enumerate(FINE_GAMMA_TRACKING_LEVELS[1:], start=1)
            ],
        ]
        session = _sdr_session(
            black_nits=black_nits,
            gamma_workflow="fine",
            gamma_measurements=gamma_meas,
        )

        view = session_view(session)
        assert view["quality_gates"]["gamma"]["passed"] is False

        gamma_data = view["gamma_data"]
        m_5 = gamma_data["measurements"][0]
        assert m_5["effective_gamma"] == pytest.approx(8.0)
        assert m_5["delta_e"] > 2.0

        plan = gamma_data["control_plan"]
        assert len(plan) == len(FINE_GAMMA_TRACKING_LEVELS)
        plan_by_ctrl = {entry["control"]: entry for entry in plan}
        assert plan_by_ctrl["5%"]["direction"] == "up"
        assert plan_by_ctrl["5%"]["amount"] == 5
        assert plan_by_ctrl["5%"]["summary"] == "Raise 5% by 5"
        assert plan_by_ctrl["5%"]["effective_gamma"] == pytest.approx(8.0)
        for pct in FINE_GAMMA_TRACKING_LEVELS[1:]:
            entry = plan_by_ctrl[f"{pct}%"]
            assert entry["direction"] == "hold", entry

        joined_recs = " ".join(gamma_data["recommendations"]).lower()
        assert "too dark" in joined_recs
        assert "overall gamma is close" not in joined_recs

        report = report_payload(session)
        assert report["gamma_measurements"][0]["effective_gamma"] == pytest.approx(8.0)

    @pytest.mark.parametrize("crushed_y", [0.100, 0.099])
    def test_all_four_quick_points_at_or_below_floor_produce_raise_plan(self, crushed_y):
        """If all four quick points sit at or below the floor, both U8G and
        preset TVs must advise raising/brightening rather than returning an
        empty plan and 'Take another gamma reading'."""
        black_nits = 0.10
        gamma_meas = [
            _gray_at_nits(p, crushed_y, label=f"Gamma {p}%", second=i)
            for i, p in enumerate(GAMMA_TRACKING_LEVELS)
        ]

        u8g_session = _sdr_session(
            tv_key="u8g",
            black_nits=black_nits,
            gamma_measurements=gamma_meas,
        )
        u8g_view = session_view(u8g_session)
        assert u8g_view["quality_gates"]["gamma"]["passed"] is False
        u8g_plan = u8g_view["gamma_data"]["control_plan"]
        assert [entry["control"] for entry in u8g_plan] == ["20%", "40%", "60%", "80%"]
        for entry in u8g_plan:
            assert entry["direction"] == "up", entry
            assert entry["amount"] == 5, entry
            assert entry["summary"] == f"Raise {entry['control']} by 5", entry
            assert entry["effective_gamma"] == pytest.approx(8.0), entry
        u8g_recs = " ".join(u8g_view["gamma_data"]["recommendations"]).lower()
        assert "too dark" in u8g_recs
        assert "take another gamma reading" not in u8g_recs

        tcl_session = _sdr_session(
            tv_key="tcl7105x",
            black_nits=black_nits,
            gamma_measurements=gamma_meas,
        )
        tcl_view = session_view(tcl_session)
        assert tcl_view["quality_gates"]["gamma"]["passed"] is False
        tcl_plan = tcl_view["gamma_data"]["control_plan"]
        assert len(tcl_plan) == 1
        assert tcl_plan[0]["direction"] == "down"
        assert "lower gamma preset" in tcl_plan[0]["summary"].lower()
        tcl_recs = " ".join(tcl_view["gamma_data"]["recommendations"]).lower()
        assert "too dark" in tcl_recs
        assert "take another gamma reading" not in tcl_recs
