"""Non-colour utility helpers shared across the calibrator backend."""

from __future__ import annotations

import math
import os
import tempfile
from pathlib import Path

from calcore.colour import ciede2000, xyY_to_xyz, xyz_to_lab
from calcore.eotf import (
    bt1886_gamma_from_luminance,
    pq_eotf,
    pq_inverse_eotf,
    pq_target_nits,
)
from calcore.models import CalMode


def delta_xy(measured_xy, target_xy) -> float:
    return math.sqrt(
        (measured_xy[0] - target_xy[0]) ** 2 + (measured_xy[1] - target_xy[1]) ** 2
    )


def decode_range_for(signal_range: str, code_scale: str) -> str:
    """Range name for ``stimulus_pct_from_code_value``: tags 10-bit codes.

    A code value alone does not say which scale it is on (200 is valid in
    both), so 10-bit sessions decode as ``full10`` / ``limited10``.
    """
    if code_scale == "10bit" and signal_range in ("full", "limited"):
        return f"{signal_range}10"
    return signal_range


def stimulus_pct_from_code_value(value: int, signal_range: str = "auto") -> float:
    if signal_range == "auto":
        if value > 255:
            signal_range = "full10"
        elif value <= 16:
            return 0.0
        elif value >= 235:
            return 100.0
        else:
            full_range_pct = value / 255.0 * 100.0
            legal_range_pct = (value - 16) / (235 - 16) * 100.0
            snap_levels = range(0, 101, 5)

            def snap_error(pct: float) -> float:
                return min(abs(pct - level) for level in snap_levels)

            chosen_pct = (
                legal_range_pct
                if snap_error(legal_range_pct) < snap_error(full_range_pct)
                else full_range_pct
            )
            return round(chosen_pct, 1)
    if signal_range == "full10":
        return round(min(100.0, max(0.0, value / 1023.0 * 100.0)), 1)
    if signal_range == "full":
        return round(min(100.0, max(0.0, value / 255.0 * 100.0)), 1)
    if signal_range in ("limited", "limited10"):
        low, high = (64, 940) if signal_range == "limited10" else (16, 235)
        if value <= low:
            return 0.0
        if value >= high:
            return 100.0
        return round((value - low) / (high - low) * 100.0, 1)
    return 0.0


def gamma_from_luminance(measured_nits, peak_nits, stimulus_pct, black_nits=0.0):
    """Effective gamma of a measured grayscale point.

    ``black_nits`` is the panel's measured black floor (0% luminance). Left at
    its default of 0.0, this is the plain through-origin power law
    ``log(Y/peak) / log(stim)``. Passed a real measured floor, it instead
    fits against the BT.1886 EOTF (which the floor flattens at the low end),
    so a perfectly-tracking SDR panel with a realistic black level reports
    its true gamma instead of a biased low one (issue #637). Valid crushed
    shadow readings at or below a positive floor return the same 8.0 upper
    bound as readings just above the floor so they remain in gamma guidance
    and gates (issue #724).
    """
    if (
        not math.isfinite(measured_nits)
        or not math.isfinite(peak_nits)
        or not math.isfinite(stimulus_pct)
        or stimulus_pct <= 0
        or stimulus_pct >= 100
        or peak_nits <= 0
        or measured_nits <= 0
        or measured_nits > peak_nits
    ):
        return None
    normalised_in = stimulus_pct / 100.0
    floor = (
        black_nits
        if black_nits is not None and math.isfinite(black_nits) and black_nits > 0
        else 0.0
    )
    if 0 < floor < peak_nits and measured_nits <= floor:
        # Matches bt1886_gamma_from_luminance's upper bound (gamma_hi=8.0).
        return 8.0
    return bt1886_gamma_from_luminance(measured_nits, peak_nits, normalised_in, floor)


def is_pq_eotf(eotf: str) -> bool:
    """True when the EOTF label denotes PQ / SMPTE ST.2084."""
    e = (eotf or "").lower()
    return "pq" in e or "2084" in e


def is_bt1886_eotf(eotf: str) -> bool:
    """True when the EOTF label denotes ITU-R BT.1886."""
    return "1886" in (eotf or "").lower()


# A PQ stimulus point is "above the knee" — inside the firmware tone-mapping
# region — when its absolute ST.2084 reference luminance exceeds the panel
# peak. This is a hard criterion (the reference is literally unreachable on
# this panel) so genuine midtone errors below the knee are never suppressed.
# See issue #548 and QE_AUDIT.md.


def pq_point_above_knee(stimulus_pct: float, peak_nits: float) -> bool:
    """True when the ST.2084 reference luminance at ``stimulus_pct`` exceeds
    the panel peak — i.e. firmware tone mapping is active and the point must
    not be "corrected" via menu controls (issue #548 / QE_AUDIT.md).

    ST.2084 is an absolute EOTF: the encoded signal maps directly to nits,
    not to a fraction of the display's peak. When the reference for a stimulus
    exceeds what the panel can actually produce, firmware tone mapping takes
    over and the measured luminance will always read as "too dark" relative to
    that reference. Such points must not be "corrected" via menu controls — the
    operator would chase the tone-mapping wall forever (issue #548).

    Delegates to ``calcore.eotf.pq_target_nits`` so the clipping notion lives
    in one place: a point is above the knee exactly when ``pq_target_nits``
    clips its reference (``pq_target_nits(n, peak) < pq_eotf(n)``).
    """
    if peak_nits <= 0 or stimulus_pct <= 0 or stimulus_pct >= 100:
        return False
    n = stimulus_pct / 100.0
    return pq_target_nits(n, peak_nits) < pq_eotf(n)


def eotf_from_luminance(measured_nits, peak_nits, stimulus_pct, eotf="gamma", black_nits=0.0):
    """Effective tracking exponent of a measured point under its session EOTF.

    For power-law / BT.1886 EOTFs this returns the plain effective gamma
    ``log(Y/peak) / log(stim/100)`` — compare it against the target gamma
    (e.g. 2.2 / 2.4).

    For PQ (SMPTE ST.2084) the panel does not follow a power law, so a plain
    gamma is meaningless. Instead we encode the *measured* luminance back to a
    PQ signal with the inverse ST.2084 OETF and report the exponent relative to
    the stimulus: ``log(pq_signal(Y)) / log(stim/100)``. Perfect PQ tracking
    yields 1.0 (compare against a target of 1.0, not 2.2); values above 1.0 mean
    the point is too dark, below 1.0 too bright.

    Examples:
        PQ reference at 50% stimulus is ~92.25 nits, so a display hitting that
        tracks perfectly::

            >>> round(eotf_from_luminance(92.25, 1000, 50, "PQ (ST.2084)"), 2)
            1.0

        A point measuring 250 nits at 50% is far brighter than the 92-nit
        reference, so tracking drops below 1.0::

            >>> round(eotf_from_luminance(250, 1000, 50, "PQ (ST.2084)"), 2)
            0.73

        Half the reference luminance (~46 nits) is too dark, so tracking rises
        above 1.0::

            >>> round(eotf_from_luminance(46.1, 1000, 50, "PQ (ST.2084)"), 2)
            1.21
    """
    # stimulus_pct is in (0, 100) past this guard, so normalised_in is in (0, 1).
    if (
        not math.isfinite(measured_nits)
        or not math.isfinite(peak_nits)
        or not math.isfinite(stimulus_pct)
        or stimulus_pct <= 0
        or stimulus_pct >= 100
        or peak_nits <= 0
    ):
        return None
    normalised_in = stimulus_pct / 100.0
    if is_pq_eotf(eotf):
        if measured_nits <= 0:
            return None
        pq_signal = pq_inverse_eotf(measured_nits)
        if pq_signal <= 0 or pq_signal >= 1.0:
            return None
        return math.log(pq_signal) / math.log(normalised_in)
    # Power-law and BT.1886 (BT.1886 with a near-zero black floor reduces to a
    # pure power law, which is the regime SDR panels operate in).
    return gamma_from_luminance(measured_nits, peak_nits, stimulus_pct, black_nits)


def delta_e_ciede2000_xyY(
    x1: float,
    y1: float,
    Y1: float,
    x2: float,
    y2: float,
    Y2: float,
) -> float:
    lab1 = xyz_to_lab(xyY_to_xyz(x1, y1, Y1))
    lab2 = xyz_to_lab(xyY_to_xyz(x2, y2, Y2))
    return ciede2000(lab1, lab2)


def rating_emoji(delta_e: float) -> str:
    if delta_e <= 1.0:
        return "[bold green]★★★ Excellent[/bold green]"
    if delta_e <= 2.0:
        return "[green]★★☆ Good[/green]"
    if delta_e <= 3.0:
        return "[yellow]★☆☆ Acceptable[/yellow]"
    return "[red]✗ Needs work[/red]"


def direction_hint(measured_val, target_val, label="") -> str:
    diff = measured_val - target_val
    if abs(diff) < 0.001:
        return "[green]On target[/green]"
    if diff > 0:
        return f"[yellow]↓ Decrease {label}[/yellow]"
    return f"[cyan]↑ Increase {label}[/cyan]"


_MEASUREMENT_BUCKETS = (
    "pre_measurements",
    "wb_measurements",
    "gamma_measurements",
    "cms_measurements",
    "post_measurements",
)


def get_all_measurements(session: dict) -> list:
    """Return a flat list of all measurements across every bucket."""
    result: list = []
    for key in _MEASUREMENT_BUCKETS:
        bucket = session.get(key)
        if bucket:
            result.extend(bucket)
    return result


# Workflow step -> the bucket holding that step's readings. The pre and post
# ramps are separate calibration states; the four steps between them adjust the
# panel and are anchored to the luminance step's white.
_PHASE_BUCKETS = {
    "select_mode": "pre_measurements",
    "prepare": "pre_measurements",
    "pre_grayscale": "pre_measurements",
    "luminance": "lum_measurements",
    "white_balance": "wb_measurements",
    "gamma": "gamma_measurements",
    "color_tuner": "cms_measurements",
    "post_grayscale": "post_measurements",
    "suggested_patches": "post_measurements",
    "report": "post_measurements",
}


def _decode_range(session: dict) -> str:
    return decode_range_for(
        session.get("signal_range", "auto"), session.get("code_scale", "8bit")
    )


def _gray_level(m, decode_range: str):
    """Stimulus percentage of a grayscale reading, None for a colour."""
    rgb = m.stimulus_rgb
    if not rgb or not rgb[0] == rgb[1] == rgb[2]:
        return None
    return stimulus_pct_from_code_value(rgb[0], decode_range)


def _latest_by_patch(measurements: list) -> list:
    latest = {tuple(m.stimulus_rgb) if m.stimulus_rgb else id(m): m for m in measurements}
    return list(latest.values())


def _latest_pass(bucket: list, stop_on_out_of_order: bool = True) -> list:
    """The most recently appended run of readings in *bucket*.

    ``stop_on_out_of_order=False`` also keeps runs whose timestamps descend
    (an export written newest-row-first, #828): the session-break gap check
    is direction-agnostic, so a stale appended export still splits off.
    """
    from .session import _latest_contiguous, parse_measurement_timestamp

    untimed: list = []
    for m in reversed(bucket):
        if parse_measurement_timestamp(m.timestamp) is not None:
            break
        untimed.append(m)
    # Readings with no usable timestamp at the end are the newest ones; an
    # older export appended after a newer one must not merge with it.
    return untimed[::-1] or _latest_contiguous(
        bucket, stop_on_out_of_order=stop_on_out_of_order
    )


def get_phase_measurements(session: dict) -> list:
    """Return the readings to score for the session's current step (#726).

    Ramps: the latest pass only, as ``/report`` scores it. An earlier pass is
    never blended in; ``get_phase_references`` supplies a missing white or
    black. White balance counts the latest gain and offset readings, colour
    tuner the latest reading of each colour, and gamma the latest pass at the
    workflow's levels. ``suggested_patches`` also carries the colour readings.
    Empty when the current step has nothing measured.
    """
    # Imported here because calibrator.session imports this module.
    from .session import (
        gamma_levels_for_session,
        latest_cms_measurements,
        latest_gamma_pass,
        latest_wb_measurements,
    )

    step = session.get("step")
    key = _PHASE_BUCKETS.get(step)
    if key is None:
        return []
    bucket = session.get(key) or []
    # Before the first luminance reading nothing has been adjusted, so the
    # pre-cal ramp still describes the panel.
    if step == "luminance" and not bucket:
        key, bucket = "pre_measurements", session.get("pre_measurements") or []
    if not bucket:
        return []

    if key == "wb_measurements":
        roles = [m for m in latest_wb_measurements(bucket).values() if m is not None]
        return roles or _latest_by_patch(bucket)
    if key == "cms_measurements":
        return list(latest_cms_measurements(bucket).values())
    if key == "gamma_measurements":
        return latest_gamma_pass(
            _latest_pass(bucket),
            gamma_levels_for_session(session),
            session.get("signal_range", "auto"),
            session.get("code_scale", "8bit"),
            detect_sessions=False,
        )

    if key in (session.get("merged_grayscale_buckets") or ()):
        selected = _latest_by_patch(bucket)
    else:
        # Tolerate descending timestamps (#828): the /next gate's run
        # selection does, and scoring must select the same run or
        # /next-settings reports incomplete on a full ramp. Gamma keeps
        # stop_on_out_of_order=True — its pass tests treat append order as
        # "latest".
        selected = _latest_by_patch(_latest_pass(bucket, stop_on_out_of_order=False))
    if step == "suggested_patches":
        cms = session.get("cms_measurements") or []
        selected += latest_cms_measurements(cms).values()
    return selected


def get_phase_references(session: dict, measurements: list) -> dict:
    """``analyze()`` keyword arguments for white/black measured outside *measurements*.

    The SDR luminance step judges absolute level, so its white is scored
    against the configured peak; HDR peak is panel-limited. The adjustment
    steps are normalised like ``/report``: the luminance step's white (#723)
    and the measured black floor (#724), neither of them scored. A ramp
    supplies its own unless it lacks a plausible white or a black.
    """
    from .session import measured_black_nits, reference_peak_nits, validate_peak_luminance

    target = session.get("target")
    step = session.get("step")
    if target is None:
        return {}
    if step == "luminance":
        if target.mode == CalMode.SDR:
            return {"reference_peak_y": target.peak_luminance_nits}
        if session.get("lum_measurements"):
            return {}
    if step in ("white_balance", "gamma", "color_tuner"):
        return {
            "reference_peak_y": reference_peak_nits(session, target),
            "reference_black_y": measured_black_nits(session),
        }

    decode_range = _decode_range(session)
    grays = [(m, pct) for m in measurements if (pct := _gray_level(m, decode_range)) is not None]
    references: dict = {}
    if not any(pct >= 99.5 and validate_peak_luminance(m.Y, target)["valid"] for m, pct in grays):
        references["reference_peak_y"] = reference_peak_nits(
            session,
            target,
            use_luminance_step=_PHASE_BUCKETS.get(step) == "post_measurements",
        )
    if not any(pct <= 0.5 for _, pct in grays):
        references["reference_black_y"] = measured_black_nits(session)
    return references


def get_phase_patch_count(session: dict):
    """Patches that make the current step complete; None keeps the sweep heuristic."""
    from .profiles import TV_PROFILES
    from .session import gamma_levels_for_session, grayscale_levels_for_ramp

    step = session.get("step")
    if step in ("pre_grayscale", "post_grayscale", "report"):
        return len(grayscale_levels_for_ramp(session.get("grayscale_ramp_steps", 11)))
    if step == "luminance":
        return 1
    if step == "white_balance":
        return 2
    if step == "gamma":
        return len(gamma_levels_for_session(session))
    if step == "color_tuner":
        profile = TV_PROFILES.get(session.get("tv_key"))
        return len(profile.CMS_COLOURS) if profile else None
    return None


def get_phase_completeness(session: dict) -> tuple[bool, str]:
    """Return ``(complete, detail)`` for the session's current step (#823).

    Mirrors the completion rules enforced by ``step_quality`` and ``next_step``
    so ``/next-settings`` never emits ``converged`` on a partial pass while the
    quality gate fails and ``/next`` rejects with 400.
    """
    from .profiles import TV_PROFILES
    from .session import (
        gamma_levels_for_session,
        grayscale_levels_covered,
        grayscale_levels_for_ramp,
        latest_cms_measurements,
        latest_gamma_pass,
        latest_wb_measurements,
    )

    step = session.get("step")
    signal_range = session.get("signal_range", "auto")
    code_scale = session.get("code_scale", "8bit")

    if step in ("pre_grayscale", "post_grayscale", "report", "suggested_patches"):
        key = "pre_measurements" if step == "pre_grayscale" else "post_measurements"
        bucket = session.get(key) or []
        levels = grayscale_levels_for_ramp(session.get("grayscale_ramp_steps", 11))
        # Mirror next_step's gate exactly (#828): same call, same
        # detect_sessions flag. Pre-selecting a "latest pass" here used to
        # disagree with the gate on descending-timestamp CSVs — the gate's
        # run selection tolerates reversed row order, _latest_pass stopped
        # at the first out-of-order pair and reported 1/11 on a full ramp.
        done, missing = grayscale_levels_covered(
            bucket,
            levels,
            signal_range=signal_range,
            code_scale=code_scale,
            detect_sessions=key not in (session.get("merged_grayscale_buckets") or ()),
        )
        total = len(levels)
        if done < total:
            missing_str = ", ".join(f"{lvl}%" for lvl in missing)
            return (
                False,
                f"Ramp incomplete: {done}/{total} levels covered (missing {missing_str}).",
            )
        return True, ""

    if step == "luminance":
        if not session.get("lum_measurements"):
            return (
                False,
                "Luminance incomplete: 0/1 readings (take a 100% white reading first).",
            )
        return True, ""

    if step == "white_balance":
        latest_wb = latest_wb_measurements(session.get("wb_measurements") or [])
        missing_roles = [role for role in ("gain", "offset") if not latest_wb.get(role)]
        if missing_roles:
            done = 2 - len(missing_roles)
            return (
                False,
                f"White balance incomplete: {done}/2 readings (missing {', '.join(missing_roles)}).",
            )
        return True, ""

    if step == "gamma":
        gamma_levels = gamma_levels_for_session(session)
        latest = latest_gamma_pass(
            _latest_pass(session.get("gamma_measurements") or []),
            gamma_levels,
            signal_range,
            code_scale,
            detect_sessions=False,
        )
        if len(latest) < len(gamma_levels):
            return (
                False,
                f"Gamma pass incomplete: {len(latest)}/{len(gamma_levels)} levels measured.",
            )
        return True, ""

    if step == "color_tuner":
        profile = TV_PROFILES.get(session.get("tv_key"))
        if profile:
            expected = set(profile.CMS_COLOURS)
            latest_cms = latest_cms_measurements(session.get("cms_measurements") or [])
            present = expected & set(latest_cms)
            if len(present) < len(expected):
                missing_colours = sorted(expected - present)
                return (
                    False,
                    f"Color tuner incomplete: {len(present)}/{len(expected)} colors "
                    f"(missing {', '.join(missing_colours)}).",
                )
        return True, ""

    return True, ""


def atomic_write_text(path: Path, text: str) -> None:
    """Atomically write *text* to *path* via tmp + os.replace.

    A crash or OSError mid-write leaves the previously-persisted file
    intact rather than a truncated/corrupt file on disk.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        # fsync the directory so the rename itself is durable across
        # crash/power loss (POSIX only; Windows lacks O_DIRECTORY).
        if hasattr(os, "O_DIRECTORY"):
            dir_fd = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
