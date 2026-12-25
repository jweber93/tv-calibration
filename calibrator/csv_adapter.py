import logging
from typing import List, Dict, Any, Optional
from datetime import datetime

from calcore.models import Patch
from calibrator.session import CalibrationTarget
from calibrator.zro_import import (
    GAMMA_TARGET_PCTS,
    PCT_SNAP_TOLERANCE,  # noqa: F401 — re-exported; pinned by test_bucket_constants_shared_with_zro_import
    WB_GAIN_TARGET_PCT,
    WB_OFFSET_TARGET_PCT,
    _nearest_target_pct,
    _rgb_to_colour_name,
)
from calibrator.utils import stimulus_pct_from_code_value

logger = logging.getLogger(__name__)

# Session steps that should route grayscale to pre/post buckets
_PRE_STEPS = {"pre_grayscale", "prepare", "select_mode"}
_POST_STEPS = {"post_grayscale", "suggested_patches", "report"}


def _stimulus_pct_from_patch(patch: Patch, signal_range: str = "auto") -> float:
    """Derive stimulus percentage from a grayscale patch's RGB target values."""
    if not patch.is_grayscale:
        return 0.0
    val = patch.r_target  # r == g == b for grayscale
    return stimulus_pct_from_code_value(val, signal_range)


def _bucket_for_grayscale(stim_pct: float, session_step: Optional[str]) -> List[str]:
    """
    Return the list of bucket names a grayscale patch belongs to.

    A single patch can populate multiple buckets (e.g. 80% gray goes to both
    wb_measurements and gamma_measurements), plus the primary grayscale bucket.
    """
    buckets: List[str] = []

    # Primary grayscale bucket based on session step
    if session_step in _PRE_STEPS:
        buckets.append("pre_measurements")
    elif session_step in _POST_STEPS:
        buckets.append("post_measurements")
    elif stim_pct >= 99.0:
        # No session step, or mid-workflow (luminance/white_balance/gamma/
        # color_tuner): lum_measurements is not an "unclassified neutral
        # patch" bin — _locked_import, quality gates, and next_step all read
        # it as "measurements of 100% white". Only a near-peak-white reading
        # may land there; anything lower snaps into its own wb/gamma bucket
        # below (or no primary bucket at all), matching how
        # zro_import._process_grayscale_group classifies rows. Routing every
        # mid-ramp gray patch here silently overwrote peak_luminance (#655).
        buckets.append("lum_measurements")

    # Luminance reference: 100% white
    if stim_pct >= 99.0:
        buckets.append("lum_measurements")

    # White balance: 80% gain, 30% offset
    if _nearest_target_pct(stim_pct, (WB_GAIN_TARGET_PCT, WB_OFFSET_TARGET_PCT)) is not None:
        buckets.append("wb_measurements")

    # Gamma tracking: snap to nearest 5% step
    if _nearest_target_pct(stim_pct, GAMMA_TARGET_PCTS) is not None:
        buckets.append("gamma_measurements")

    # Deduplicate while preserving order (e.g. lum_measurements may be added twice)
    return list(dict.fromkeys(buckets))


def patches_to_session_buckets(
    patches: List[Patch],
    target: CalibrationTarget,
    session_step: Optional[str] = None,
    signal_range: str = "auto",
    code_scale: str = "8bit",
) -> Dict[str, List[Dict[str, Any]]]:
    """
    Convert a list of generic measurement patches into the session bucket structure.

    Args:
        patches: List of Patch objects to route
        target: Calibration target configuration
        session_step: Current step in calibration workflow (e.g., "pre_grayscale", "post_grayscale")
        signal_range: Signal range for stimulus calculation ("auto", "full"; default "auto")
        code_scale: Code scale for stimulus calculation ("8bit", "10bit"; default "8bit")
            Note: when signal_range="full" and code_scale="10bit", stimulus percentages are
            recontextualized using decode_range="full10"

    Mapping logic:
    - Color patches go to cms_measurements.
    - Grayscale patches are routed by stimulus level:
        * 100% white (>=99%) -> lum_measurements
        * ~80% gray -> wb_measurements (Gain)
        * ~30% gray -> wb_measurements (Offset)
        * 5-95% in 5% steps -> gamma_measurements
      Additionally, the session step determines whether grayscale patches land
      in pre_measurements (pre-calibration) or post_measurements (post-calibration).
    """
    buckets: Dict[str, List[Dict[str, Any]]] = {
        "pre_measurements": [],
        "cms_measurements": [],
        "lum_measurements": [],
        "wb_measurements": [],
        "gamma_measurements": [],
        "post_measurements": [],
    }

    # Stamp with offset-aware local time so browsers convert to their own
    # timezone even on UTC servers; parse_measurement_timestamp normalizes
    # aware values when comparing against naive ZRO rows (#721).
    now_iso = datetime.now().astimezone().isoformat()
    decode_range = "full10" if (signal_range == "full" and code_scale == "10bit") else signal_range

    for patch in patches:
        if not patch.is_grayscale:
            label = _rgb_to_colour_name(
                patch.r_target, patch.g_target, patch.b_target, signal_range, code_scale
            )
            buckets["cms_measurements"].append(
                _build_measurement_dict(patch, now_iso, label)
            )
        else:
            stim_pct = _stimulus_pct_from_patch(patch, decode_range)
            patch_buckets = _bucket_for_grayscale(stim_pct, session_step)
            meas_dict = _build_measurement_dict(patch, now_iso)
            for bucket in patch_buckets:
                buckets[bucket].append(meas_dict)

    # Log for debugging
    for bucket, items in buckets.items():
        if items:
            logger.debug(
                f"patches_to_session_buckets: assigned {len(items)} patches to {bucket}"
            )

    return buckets


def _build_measurement_dict(
    patch: Patch, now_iso: str, label: Optional[str] = None
) -> Dict[str, Any]:
    """Build a measurement dict from a Patch object."""
    X, Y, Z = patch.meas_xyz
    if patch.meas_yxy is not None:
        Y_yxy, x, y = patch.meas_yxy
        Y = Y_yxy
    else:
        sum_xyz = X + Y + Z
        if sum_xyz > 0:
            x = X / sum_xyz
            y = Y / sum_xyz
        else:
            x = y = 0.0

    return {
        "X": X,
        "Y": Y,
        "Z": Z,
        "x": x,
        "y": y,
        "timestamp": now_iso,
        "label": patch.label if label is None else label,
        "stimulus_rgb": [patch.r_target, patch.g_target, patch.b_target],
    }
