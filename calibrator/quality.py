"""Quality-gate evaluation extracted from server.py."""

from __future__ import annotations

from typing import Any, Dict, Optional

from calcore.llm import LUMINANCE_GATE_PCT
from calcore.models import CalibrationTarget, CalMode
from .profiles import TVProfile
from .guidance import measurement_stimulus_pct
from .session import (
    grayscale_levels_for_ramp,
    grayscale_levels_covered,
    latest_gamma_pass,
    latest_wb_measurements,
    m_to_dict,
    gamma_levels_for_session,
    measured_black_nits,
    scoring_target,
    validate_peak_luminance,
)
from .utils import gamma_from_luminance

QG_WB_DE_THRESHOLD = 1.5
QG_CMS_DE_THRESHOLD = 3.0
QG_GAMMA_THRESHOLD = 0.05
QG_LUMINANCE_PCT = LUMINANCE_GATE_PCT


def step_quality(
    session: Dict[str, Any],
    tv: Optional[TVProfile],
    black_nits: Optional[float] = None,
) -> Dict[str, Any]:
    target: Optional[CalibrationTarget] = session.get("target")
    signal_range = session.get("signal_range", "auto")
    code_scale = session.get("code_scale", "8bit")
    gates: Dict[str, Any] = {}

    peak = session.get("peak_luminance", 0.0)
    if peak > 0 and target:
        if target.mode == CalMode.SDR:
            target_nits = target.peak_luminance_nits
            pct_err = abs(peak - target_nits) / target_nits * 100
            gates["luminance"] = {
                "passed": pct_err <= QG_LUMINANCE_PCT,
                "score": round(pct_err, 1),
                "threshold": QG_LUMINANCE_PCT,
                "unit": "%",
                "label": f"Peak nits ±{QG_LUMINANCE_PCT:.0f}%",
                "detail": f"{peak:.0f} nits (target {target_nits:.0f})",
            }
        else:
            # HDR peak is panel-limited, not tuned to match the mastering
            # reference — gate on plausibility, not proximity to target (#546).
            validation = validate_peak_luminance(peak, target)
            bounds = validation["bounds"]
            gates["luminance"] = {
                "passed": validation["valid"],
                "score": round(peak, 1),
                "threshold": bounds["max"],
                "unit": "nits",
                "label": f"Peak within {bounds['min']:.0f}-{bounds['max']:.0f} nits",
                "detail": f"{peak:.0f} nits measured (panel-limited HDR peak)",
            }

    # Only the luminance gate above judges absolute level. The gates below score
    # against the measured white so its error isn't counted twice (#723), and
    # share the panel's measured black floor with session_view (#724).
    score_target = scoring_target(session, target) if target else None
    if black_nits is None:
        black_nits = measured_black_nits(session)

    wb = session.get("wb_measurements", [])
    if wb and score_target:
        latest_wb = latest_wb_measurements(wb)
        gain_m = latest_wb.get("gain")
        offset_m = latest_wb.get("offset")
        gain_de = (
            m_to_dict(gain_m, score_target, signal_range, code_scale, black_nits=black_nits)["delta_e"]
            if gain_m
            else None
        )
        offset_de = (
            m_to_dict(offset_m, score_target, signal_range, code_scale, black_nits=black_nits)["delta_e"]
            if offset_m
            else None
        )
        scores = [x for x in (gain_de, offset_de) if x is not None]
        if scores:
            worst = max(scores)
            both_present = gain_de is not None and offset_de is not None
            parts = []
            if gain_de is not None:
                parts.append(f"Gain ΔE {gain_de:.2f}")
            if offset_de is not None:
                parts.append(f"Offset ΔE {offset_de:.2f}")
            gates["white_balance"] = {
                "passed": both_present and worst < QG_WB_DE_THRESHOLD,
                "score": round(worst, 2),
                "threshold": QG_WB_DE_THRESHOLD,
                "unit": "ΔE",
                "label": f"ΔE < {QG_WB_DE_THRESHOLD:.1f}",
                "detail": ", ".join(parts),
            }

    g_meas = session.get("gamma_measurements", [])
    if g_meas and score_target and score_target.gamma > 0:
        gamma_levels = gamma_levels_for_session(session)
        latest_pass = latest_gamma_pass(g_meas, gamma_levels, signal_range, code_scale)
        if latest_pass:
            peak_nits = score_target.peak_luminance_nits
            target_gamma = score_target.gamma
            deltas = []
            for measurement in latest_pass:
                stim_pct = measurement_stimulus_pct(measurement, signal_range, code_scale)
                if stim_pct is None:
                    continue
                gamma_value = gamma_from_luminance(measurement.Y, peak_nits, stim_pct, black_nits)
                if gamma_value is not None:
                    deltas.append(abs(gamma_value - target_gamma))
            if deltas:
                worst_d = max(deltas)
                gates["gamma"] = {
                    "passed": worst_d <= QG_GAMMA_THRESHOLD,
                    "score": round(worst_d, 3),
                    "threshold": QG_GAMMA_THRESHOLD,
                    "unit": "Δγ",
                    "label": f"γ ±{QG_GAMMA_THRESHOLD}",
                    "detail": f"Worst Δγ {worst_d:.3f} (target γ {target_gamma})",
                }

    cms = session.get("cms_measurements", [])
    if cms and score_target and tv:
        expected_colours = set(tv.CMS_COLOURS)
        latest_per_colour = {}
        for measurement in cms:
            colour = (measurement.label or "").replace(" 100%", "")
            if colour in expected_colours:
                latest_per_colour[colour] = measurement
        if latest_per_colour:
            de_map = {
                c: m_to_dict(m, score_target, signal_range, code_scale, black_nits=black_nits)["delta_e"]
                for c, m in latest_per_colour.items()
            }
            # Drop colours whose latest reading was invalid (ΔE is None) before
            # aggregating; comparing None against floats raises TypeError in
            # max() and would 500 the whole session view (cf. WB gate above).
            valid_de_map = {c: de for c, de in de_map.items() if de is not None}
            if valid_de_map:
                worst_de = max(valid_de_map.values())
                worst_colour = max(valid_de_map, key=valid_de_map.__getitem__)
                all_present = expected_colours == set(valid_de_map)
                gates["color_tuner"] = {
                    "passed": all_present and worst_de < QG_CMS_DE_THRESHOLD,
                    "score": round(worst_de, 2),
                    "threshold": QG_CMS_DE_THRESHOLD,
                    "unit": "ΔE",
                    "label": f"All ΔE < {QG_CMS_DE_THRESHOLD:.1f}",
                    "detail": f"Worst: {worst_colour} ΔE {worst_de:.2f}" + ("" if all_present else f" ({len(valid_de_map)}/{len(expected_colours)} colors)"),
                }

    merged_buckets = set(session.get("merged_grayscale_buckets") or ())
    for phase, key in (("pre_grayscale", "pre_measurements"), ("post_grayscale", "post_measurements")):
        measurements = session.get(key, [])
        if measurements:
            levels = grayscale_levels_for_ramp(session.get("grayscale_ramp_steps", 11))
            done, missing = grayscale_levels_covered(
                measurements, levels, signal_range=signal_range, code_scale=code_scale,
                detect_sessions=key not in merged_buckets,
            )
            total = len(levels)
            detail = f"{done}/{total} patches"
            if missing:
                detail += " (missing " + ", ".join(f"{lvl}%" for lvl in missing) + ")"
            gates[phase] = {
                "passed": done >= total,
                "score": done,
                "threshold": total,
                "unit": "patches",
                "label": f"{total}-point ramp",
                "detail": detail,
            }

    return gates
