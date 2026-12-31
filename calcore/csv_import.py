from __future__ import annotations

import csv
import io
import math
import os
import re
from typing import List, Literal

from .colour import xyY_to_xyz
from .models import Patch


class ParsedPatches(list):
    """Parsed patches with the number of non-empty rows skipped."""

    def __init__(self, patches: List[Patch], unknown_rows: int):
        super().__init__(patches)
        self.unknown_rows = unknown_rows


def parse_float(s: str) -> float:
    """Reject non-finite measurements before conversion or session storage."""
    value = float(s.strip().replace("ms", ""))
    if not _is_finite(value):
        raise ValueError(f"Row contains non-finite value: {value}")
    return value


def parse_int(s: str) -> int:
    return int(float(s.strip()))


def is_number(s: str) -> bool:
    try:
        float(s.strip().replace("ms", ""))
        return True
    except Exception:
        return False


def _is_finite(v: float) -> bool:
    """Return True if *v* is a finite (non-NaN, non-inf) float."""
    return math.isfinite(v)


def _xyY_to_finite_xyz(x: float, y: float, Y: float) -> tuple[float, float, float]:
    """Convert xyY to XYZ and reject overflow into non-finite values."""
    X, out_Y, Z = xyY_to_xyz(x, y, Y)
    if not (_is_finite(X) and _is_finite(out_Y) and _is_finite(Z)):
        raise ValueError(
            f"Row contains non-finite XYZ derived from (Y={Y}, x={x}, y={y})"
        )
    return (X, out_Y, Z)


def _classify_headerless_row(
    v4: float, v5: float, v6: float, explicit_format: Literal["xyY", "XYZ"],
) -> tuple[tuple[float, float, float], tuple[float, float, float] | None]:
    """Return (meas_xyz, meas_yxy) for a headerless row.

    *explicit_format* must be provided by the caller; auto-detection is disabled
    because it can misclassify low-luminance XYZ as xyY.

    Raises ValueError if:
    - *explicit_format* is ``"xyY"`` and chromaticities are outside the
      plausible range [0, 0.85).  The CIE 1931 spectral locus fits within
      (0, 0.85); values above that threshold indicate XYZ data being
      misinterpreted as xyY (issue #549).
    - any coordinate is NaN or infinite.
    """
    if not (_is_finite(v4) and _is_finite(v5) and _is_finite(v6)):
        raise ValueError(f"Row contains non-finite value (v4={v4}, v5={v5}, v6={v6})")

    if explicit_format == "XYZ":
        return (v4, v5, v6), None

    # explicit_format == "xyY"
    Y, x, y = v4, v5, v6
    if not (0.0 <= x < 0.85) or not (0.0 <= y < 0.85):
        raise ValueError(
            f"Row has chromaticity x={x}, y={y} — outside plausible range [0, 0.85). "
            "Did you mean to use format=XYZ (query parameter)? "
            f"Allowed format values: xyY, XYZ."
        )
    return _xyY_to_finite_xyz(x, y, Y), (Y, x, y)


def parse_measurement_csv(
    source: str | bytes | io.IOBase,
    *,
    format: Literal["xyY", "XYZ"] = None,  # type: ignore[assignment]
) -> List[Patch]:
    patches: List[Patch] = []
    unknown_rows = 0
    # Normalize input to raw string lines
    if isinstance(source, bytes):
        raw = source.decode("utf-8-sig")
    elif isinstance(source, str):
        # Distinguish between a file path and raw CSV content.
        # Use os.path.exists() so paths containing commas are handled correctly.
        if "\n" not in source and os.path.exists(source):
            with open(source, "r", newline="", encoding="utf-8-sig") as f:
                raw = f.read()
        else:
            raw = source
    else:
        raw = source.read()
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8-sig")
    raw_lines = raw.splitlines()

    first_nonempty = next((line for line in raw_lines if line.strip()), "")
    header_like = bool(re.search(r"[A-Za-z]", first_nonempty)) and "," in first_nonempty

    if header_like:
        reader = csv.DictReader(line for line in raw_lines if line.strip())
        columns = [name.strip() for name in (reader.fieldnames or []) if name]
        normalized_headers = {name.lower() for name in columns}
        raw_headers = set(columns)
        has_stimulus = all(
            any(alias in normalized_headers for alias in aliases)
            for aliases in (
                ("r_target", "stimulus_r", "r"),
                ("g_target", "stimulus_g", "g"),
                ("b_target", "stimulus_b", "b"),
            )
        )
        if not has_stimulus or not (
            {"x", "y", "z"} <= normalized_headers
            or {"y_measured", "x_measured", "y_measured_2"} <= normalized_headers
            or {"y", "x", "y2"} <= normalized_headers
            or {"Y", "x", "y"} <= raw_headers
        ):
            raise ValueError(
                "Unrecognized CSV header columns: " + ", ".join(columns)
            )

        for row in reader:
            if not any(
                isinstance(value, str) and value.strip()
                for value in row.values()
            ):
                continue
            keys = {
                k.lower().strip(): v
                for k, v in row.items()
                if k is not None and v is not None
            }
            raw_keys = {
                k.strip(): v
                for k, v in row.items()
                if k is not None and v is not None
            }
            if not keys:
                unknown_rows += 1
                continue

            rt = keys.get("r_target") or keys.get("stimulus_r") or keys.get("r")
            gt = keys.get("g_target") or keys.get("stimulus_g") or keys.get("g")
            bt = keys.get("b_target") or keys.get("stimulus_b") or keys.get("b")
            if any(value is None or not value.strip() for value in (rt, gt, bt)):
                unknown_rows += 1
                continue

            r = parse_int(rt)
            g = parse_int(gt)
            b = parse_int(bt)

            if all(k in raw_keys for k in ("Y", "x", "y")):
                if any(not raw_keys[k].strip() for k in ("Y", "x", "y")):
                    unknown_rows += 1
                    continue
                Y = parse_float(raw_keys["Y"])
                x = parse_float(raw_keys["x"])
                y = parse_float(raw_keys["y"])
                meas_xyz = _xyY_to_finite_xyz(x, y, Y)
                meas_yxy = (Y, x, y)
            elif all(k in keys for k in ("x", "y", "z")):
                if any(not keys[k].strip() for k in ("x", "y", "z")):
                    unknown_rows += 1
                    continue
                meas_xyz = (
                    parse_float(keys["x"]),
                    parse_float(keys["y"]),
                    parse_float(keys["z"]),
                )
                meas_yxy = None
            elif all(k in keys for k in ("y_measured", "x_measured", "y_measured_2")):
                if any(
                    not keys[k].strip()
                    for k in ("y_measured", "x_measured", "y_measured_2")
                ):
                    unknown_rows += 1
                    continue
                Y = parse_float(keys["y_measured"])
                x = parse_float(keys["x_measured"])
                y = parse_float(keys["y_measured_2"])
                meas_xyz = _xyY_to_finite_xyz(x, y, Y)
                meas_yxy = (Y, x, y)
            elif all(k in keys for k in ("y", "x", "y2")):
                if any(not keys[k].strip() for k in ("y", "x", "y2")):
                    unknown_rows += 1
                    continue
                Y = parse_float(keys["y"])
                x = parse_float(keys["x"])
                y = parse_float(keys["y2"])
                meas_xyz = _xyY_to_finite_xyz(x, y, Y)
                meas_yxy = (Y, x, y)
            else:
                unknown_rows += 1
                continue

            patches.append(
                Patch(
                    label=f"{r},{g},{b}",
                    r_target=r,
                    g_target=g,
                    b_target=b,
                    meas_xyz=meas_xyz,
                    meas_yxy=meas_yxy,
                    kind="grayscale" if r == g == b else "color",
                )
            )
        return ParsedPatches(patches, unknown_rows)

    if format is None:
        raise ValueError(
            "Headerless CSV detected. Explicit 'format' parameter required (\"XYZ\" or \"xyY\"). "
            "Auto-detection is unreliable and can silently misclassify data."
        )

    for line in raw_lines:
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 7:
            unknown_rows += 1
            continue
        if not all(is_number(parts[i]) for i in (1, 2, 3, 4, 5, 6)):
            unknown_rows += 1
            continue

        r = parse_int(parts[1])
        g = parse_int(parts[2])
        b = parse_int(parts[3])
        v4 = parse_float(parts[4])
        v5 = parse_float(parts[5])
        v6 = parse_float(parts[6])

        meas_xyz, meas_yxy = _classify_headerless_row(v4, v5, v6, format)

        patches.append(
            Patch(
                label=f"{r},{g},{b}",
                r_target=r,
                g_target=g,
                b_target=b,
                meas_xyz=meas_xyz,
                meas_yxy=meas_yxy,
                kind="grayscale" if r == g == b else "color",
            )
        )

    return ParsedPatches(patches, unknown_rows)
