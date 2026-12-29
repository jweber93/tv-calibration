"""Regression tests for pure-Python RGB->XYZ matrix math and target_nits_for_colour (Issue #705).

Pins the pre-change numpy outputs of ``target_nits_for_colour`` across every
supported colour, gamut, white point, and peak luminance so dropping ``numpy``
is proven behaviour-preserving.
"""

from __future__ import annotations

import ast
from pathlib import Path
import subprocess
import sys

import pytest

from calcore.colour import (
    D65_xy,
    rgb_to_xyz_matrix,
    target_xyz_for_colour,
)
from calcore.models import (
    CalMode,
    CalibrationTarget,
    DV_TARGET,
    HDR10_TARGET,
    SDR_TARGET,
)
from calcore.spaces import (
    BT2020_PRIMARIES,
    BT2020_RGB_TO_XYZ,
    BT709_PRIMARIES,
    BT709_RGB_TO_XYZ,
    P3D65_PRIMARIES,
    P3D65_RGB_TO_XYZ,
)
from calibrator.guidance import target_nits_for_colour
from calibrator.runtime import REQUIRED_PACKAGES

_REPO_ROOT = Path(__file__).resolve().parent.parent

_GAMUTS = {
    "bt709": BT709_PRIMARIES,
    "p3d65": P3D65_PRIMARIES,
    "bt2020": BT2020_PRIMARIES,
}

_WHITE_POINTS = {
    "D65": D65_xy,
    "D50": (0.3457, 0.3585),
    "D55": (0.3324, 0.3474),
    "DCI": (0.3140, 0.3510),
    "D93": (0.2832, 0.2971),
}

# Outputs recorded from the numpy implementation of target_nits_for_colour
# before refactoring (issue #705).
_RECORDED_NUMPY_OUTPUTS = {
    ("bt709", "D65", 100.0): {
        "Red": 21.3, "Green": 71.5, "Blue": 7.2,
        "Cyan": 78.7, "Magenta": 28.5, "Yellow": 92.8, "White": 100.0,
    },
    ("bt709", "D65", 120.0): {
        "Red": 25.5, "Green": 85.8, "Blue": 8.7,
        "Cyan": 94.5, "Magenta": 34.2, "Yellow": 111.3, "White": 120.0,
    },
    ("bt709", "D65", 1000.0): {
        "Red": 212.6, "Green": 715.2, "Blue": 72.2,
        "Cyan": 787.4, "Magenta": 284.8, "Yellow": 927.8, "White": 1000.0,
    },
    ("bt709", "D50", 100.0): {
        "Red": 25.0, "Green": 69.8, "Blue": 5.2,
        "Cyan": 75.0, "Magenta": 30.2, "Yellow": 94.8, "White": 100.0,
    },
    ("bt709", "D50", 120.0): {
        "Red": 30.0, "Green": 83.7, "Blue": 6.3,
        "Cyan": 90.0, "Magenta": 36.3, "Yellow": 113.7, "White": 120.0,
    },
    ("bt709", "D50", 1000.0): {
        "Red": 250.2, "Green": 697.7, "Blue": 52.1,
        "Cyan": 749.8, "Magenta": 302.3, "Yellow": 947.9, "White": 1000.0,
    },
    ("bt709", "D55", 100.0): {
        "Red": 23.5, "Green": 70.6, "Blue": 5.9,
        "Cyan": 76.5, "Magenta": 29.4, "Yellow": 94.1, "White": 100.0,
    },
    ("bt709", "D55", 120.0): {
        "Red": 28.2, "Green": 84.7, "Blue": 7.1,
        "Cyan": 91.8, "Magenta": 35.3, "Yellow": 112.9, "White": 120.0,
    },
    ("bt709", "D55", 1000.0): {
        "Red": 234.8, "Green": 705.8, "Blue": 59.4,
        "Cyan": 765.2, "Magenta": 294.2, "Yellow": 940.6, "White": 1000.0,
    },
    ("bt709", "DCI", 100.0): {
        "Red": 18.8, "Green": 75.0, "Blue": 6.2,
        "Cyan": 81.2, "Magenta": 25.0, "Yellow": 93.8, "White": 100.0,
    },
    ("bt709", "DCI", 120.0): {
        "Red": 22.6, "Green": 90.0, "Blue": 7.4,
        "Cyan": 97.4, "Magenta": 30.0, "Yellow": 112.6, "White": 120.0,
    },
    ("bt709", "DCI", 1000.0): {
        "Red": 188.4, "Green": 749.9, "Blue": 61.7,
        "Cyan": 811.6, "Magenta": 250.1, "Yellow": 938.3, "White": 1000.0,
    },
    ("bt709", "D93", 100.0): {
        "Red": 18.0, "Green": 72.3, "Blue": 9.7,
        "Cyan": 82.0, "Magenta": 27.7, "Yellow": 90.3, "White": 100.0,
    },
    ("bt709", "D93", 120.0): {
        "Red": 21.6, "Green": 86.7, "Blue": 11.6,
        "Cyan": 98.4, "Magenta": 33.3, "Yellow": 108.4, "White": 120.0,
    },
    ("bt709", "D93", 1000.0): {
        "Red": 180.2, "Green": 722.9, "Blue": 96.9,
        "Cyan": 819.8, "Magenta": 277.1, "Yellow": 903.1, "White": 1000.0,
    },
    ("p3d65", "D65", 100.0): {
        "Red": 22.9, "Green": 69.2, "Blue": 7.9,
        "Cyan": 77.1, "Magenta": 30.8, "Yellow": 92.1, "White": 100.0,
    },
    ("p3d65", "D65", 120.0): {
        "Red": 27.5, "Green": 83.0, "Blue": 9.5,
        "Cyan": 92.5, "Magenta": 37.0, "Yellow": 110.5, "White": 120.0,
    },
    ("p3d65", "D65", 1000.0): {
        "Red": 229.0, "Green": 691.7, "Blue": 79.3,
        "Cyan": 771.0, "Magenta": 308.3, "Yellow": 920.7, "White": 1000.0,
    },
    ("p3d65", "D50", 100.0): {
        "Red": 26.1, "Green": 67.9, "Blue": 5.9,
        "Cyan": 73.9, "Magenta": 32.1, "Yellow": 94.1, "White": 100.0,
    },
    ("p3d65", "D50", 120.0): {
        "Red": 31.3, "Green": 81.5, "Blue": 7.1,
        "Cyan": 88.7, "Magenta": 38.5, "Yellow": 112.9, "White": 120.0,
    },
    ("p3d65", "D50", 1000.0): {
        "Red": 261.2, "Green": 679.5, "Blue": 59.3,
        "Cyan": 738.8, "Magenta": 320.5, "Yellow": 940.7, "White": 1000.0,
    },
    ("p3d65", "D55", 100.0): {
        "Red": 24.8, "Green": 68.5, "Blue": 6.7,
        "Cyan": 75.2, "Magenta": 31.5, "Yellow": 93.3, "White": 100.0,
    },
    ("p3d65", "D55", 120.0): {
        "Red": 29.8, "Green": 82.2, "Blue": 8.0,
        "Cyan": 90.2, "Magenta": 37.8, "Yellow": 112.0, "White": 120.0,
    },
    ("p3d65", "D55", 1000.0): {
        "Red": 248.0, "Green": 685.4, "Blue": 66.6,
        "Cyan": 752.0, "Magenta": 314.6, "Yellow": 933.4, "White": 1000.0,
    },
    ("p3d65", "DCI", 100.0): {
        "Red": 20.9, "Green": 72.2, "Blue": 6.9,
        "Cyan": 79.1, "Magenta": 27.8, "Yellow": 93.1, "White": 100.0,
    },
    ("p3d65", "DCI", 120.0): {
        "Red": 25.1, "Green": 86.6, "Blue": 8.3,
        "Cyan": 94.9, "Magenta": 33.4, "Yellow": 111.7, "White": 120.0,
    },
    ("p3d65", "DCI", 1000.0): {
        "Red": 209.5, "Green": 721.6, "Blue": 68.9,
        "Cyan": 790.5, "Magenta": 278.4, "Yellow": 931.1, "White": 1000.0,
    },
    ("p3d65", "D93", 100.0): {
        "Red": 20.1, "Green": 69.5, "Blue": 10.4,
        "Cyan": 79.9, "Magenta": 30.5, "Yellow": 89.6, "White": 100.0,
    },
    ("p3d65", "D93", 120.0): {
        "Red": 24.1, "Green": 83.5, "Blue": 12.5,
        "Cyan": 95.9, "Magenta": 36.5, "Yellow": 107.5, "White": 120.0,
    },
    ("p3d65", "D93", 1000.0): {
        "Red": 200.7, "Green": 695.4, "Blue": 103.8,
        "Cyan": 799.3, "Magenta": 304.6, "Yellow": 896.2, "White": 1000.0,
    },
    ("bt2020", "D65", 100.0): {
        "Red": 26.3, "Green": 67.8, "Blue": 5.9,
        "Cyan": 73.7, "Magenta": 32.2, "Yellow": 94.1, "White": 100.0,
    },
    ("bt2020", "D65", 120.0): {
        "Red": 31.5, "Green": 81.4, "Blue": 7.1,
        "Cyan": 88.5, "Magenta": 38.6, "Yellow": 112.9, "White": 120.0,
    },
    ("bt2020", "D65", 1000.0): {
        "Red": 262.7, "Green": 678.0, "Blue": 59.3,
        "Cyan": 737.3, "Magenta": 322.0, "Yellow": 940.7, "White": 1000.0,
    },
    ("bt2020", "D50", 100.0): {
        "Red": 28.7, "Green": 66.9, "Blue": 4.5,
        "Cyan": 71.3, "Magenta": 33.1, "Yellow": 95.5, "White": 100.0,
    },
    ("bt2020", "D50", 120.0): {
        "Red": 34.4, "Green": 80.3, "Blue": 5.3,
        "Cyan": 85.6, "Magenta": 39.7, "Yellow": 114.7, "White": 120.0,
    },
    ("bt2020", "D50", 1000.0): {
        "Red": 286.5, "Green": 668.9, "Blue": 44.6,
        "Cyan": 713.5, "Magenta": 331.1, "Yellow": 955.4, "White": 1000.0,
    },
    ("bt2020", "D55", 100.0): {
        "Red": 27.7, "Green": 67.3, "Blue": 5.0,
        "Cyan": 72.3, "Magenta": 32.7, "Yellow": 95.0, "White": 100.0,
    },
    ("bt2020", "D55", 120.0): {
        "Red": 33.2, "Green": 80.8, "Blue": 6.0,
        "Cyan": 86.8, "Magenta": 39.2, "Yellow": 114.0, "White": 120.0,
    },
    ("bt2020", "D55", 1000.0): {
        "Red": 276.7, "Green": 673.3, "Blue": 50.0,
        "Cyan": 723.3, "Magenta": 326.7, "Yellow": 950.0, "White": 1000.0,
    },
    ("bt2020", "DCI", 100.0): {
        "Red": 24.6, "Green": 70.2, "Blue": 5.2,
        "Cyan": 75.4, "Magenta": 29.8, "Yellow": 94.8, "White": 100.0,
    },
    ("bt2020", "DCI", 120.0): {
        "Red": 29.6, "Green": 84.2, "Blue": 6.2,
        "Cyan": 90.4, "Magenta": 35.8, "Yellow": 113.8, "White": 120.0,
    },
    ("bt2020", "DCI", 1000.0): {
        "Red": 246.5, "Green": 701.8, "Blue": 51.7,
        "Cyan": 753.5, "Magenta": 298.2, "Yellow": 948.3, "White": 1000.0,
    },
    ("bt2020", "D93", 100.0): {
        "Red": 24.2, "Green": 68.0, "Blue": 7.7,
        "Cyan": 75.8, "Magenta": 32.0, "Yellow": 92.3, "White": 100.0,
    },
    ("bt2020", "D93", 120.0): {
        "Red": 29.1, "Green": 81.6, "Blue": 9.3,
        "Cyan": 90.9, "Magenta": 38.4, "Yellow": 110.7, "White": 120.0,
    },
    ("bt2020", "D93", 1000.0): {
        "Red": 242.4, "Green": 680.2, "Blue": 77.4,
        "Cyan": 757.6, "Magenta": 319.8, "Yellow": 922.6, "White": 1000.0,
    },
}

_RECORDED_BUILTIN_TARGETS = (
    (
        "SDR_TARGET",
        SDR_TARGET,
        {
            "Red": 25.5, "Green": 85.8, "Blue": 8.7,
            "Cyan": 94.5, "Magenta": 34.2, "Yellow": 111.3, "White": 120.0,
        },
    ),
    (
        "HDR10_TARGET",
        HDR10_TARGET,
        {
            "Red": 262.7, "Green": 678.0, "Blue": 59.3,
            "Cyan": 737.3, "Magenta": 322.0, "Yellow": 940.7, "White": 1000.0,
        },
    ),
    (
        "DV_TARGET",
        DV_TARGET,
        {
            "Red": 262.7, "Green": 678.0, "Blue": 59.3,
            "Cyan": 737.3, "Magenta": 322.0, "Yellow": 940.7, "White": 1000.0,
        },
    ),
)


class TestTargetNitsMatchesRecordedNumpyBaseline:
    @pytest.mark.parametrize(
        "gamut_name,wp_name,peak,expected_by_colour",
        [
            (g, wp, peak, expected)
            for (g, wp, peak), expected in _RECORDED_NUMPY_OUTPUTS.items()
        ],
    )
    def test_matches_recorded_outputs(self, gamut_name, wp_name, peak, expected_by_colour):
        target = CalibrationTarget(
            mode=CalMode.SDR,
            white_point_xy=_WHITE_POINTS[wp_name],
            peak_luminance_nits=peak,
            gamut=gamut_name,
            primaries=dict(_GAMUTS[gamut_name]),
        )
        for colour, expected in expected_by_colour.items():
            actual = target_nits_for_colour(target, colour)
            assert isinstance(actual, float)
            assert actual == pytest.approx(expected, abs=1e-9), (
                f"{gamut_name}/{wp_name}/{peak}/{colour}: got {actual}, expected {expected}"
            )

    @pytest.mark.parametrize("name,target,expected_by_colour", _RECORDED_BUILTIN_TARGETS)
    def test_builtin_targets_match_recorded_outputs(self, name, target, expected_by_colour):
        for colour, expected in expected_by_colour.items():
            assert target_nits_for_colour(target, colour) == pytest.approx(expected, abs=1e-9), (
                f"{name}/{colour}"
            )

    def test_zero_and_negative_peak_clamp_to_zero(self):
        for peak in (0.0, -50.0):
            target = CalibrationTarget(
                mode=CalMode.SDR,
                peak_luminance_nits=peak,
                gamut="bt709",
                primaries=dict(BT709_PRIMARIES),
            )
            assert target_nits_for_colour(target, "Green") == 0.0


class TestRgbToXyzMatrixHelper:
    @pytest.mark.parametrize(
        "primaries,reference",
        [
            (BT709_PRIMARIES, BT709_RGB_TO_XYZ),
            (P3D65_PRIMARIES, P3D65_RGB_TO_XYZ),
            (BT2020_PRIMARIES, BT2020_RGB_TO_XYZ),
        ],
    )
    def test_matches_published_d65_matrices(self, primaries, reference):
        matrix = rgb_to_xyz_matrix(primaries, D65_xy)
        for row in range(3):
            for col in range(3):
                assert matrix[row][col] == pytest.approx(reference[row][col], abs=1e-7)

    @pytest.mark.parametrize("gamut_name,primaries", _GAMUTS.items())
    @pytest.mark.parametrize("wp_name,wp", _WHITE_POINTS.items())
    def test_additive_mix_and_white_normalisation(self, gamut_name, primaries, wp_name, wp):
        r = target_xyz_for_colour(primaries, wp, "Red")
        g = target_xyz_for_colour(primaries, wp, "Green")
        b = target_xyz_for_colour(primaries, wp, "Blue")
        c = target_xyz_for_colour(primaries, wp, "Cyan")
        m = target_xyz_for_colour(primaries, wp, "Magenta")
        y = target_xyz_for_colour(primaries, wp, "Yellow")
        w = target_xyz_for_colour(primaries, wp, "White")

        assert w[1] == pytest.approx(1.0, abs=1e-12)
        total = sum(w)
        assert w[0] / total == pytest.approx(wp[0], abs=1e-12)
        assert w[1] / total == pytest.approx(wp[1], abs=1e-12)

        for i in range(3):
            assert r[i] + g[i] + b[i] == pytest.approx(w[i], abs=1e-12)
            assert g[i] + b[i] == pytest.approx(c[i], abs=1e-12)
            assert r[i] + b[i] == pytest.approx(m[i], abs=1e-12)
            assert r[i] + g[i] == pytest.approx(y[i], abs=1e-12)

    def test_singular_primaries_raise_value_error(self):
        degenerate = {
            "red": (0.3, 0.3),
            "green": (0.3, 0.3),
            "blue": (0.15, 0.06),
        }
        with pytest.raises(ValueError, match="Singular"):
            rgb_to_xyz_matrix(degenerate, D65_xy)


class TestNoNumpyDependency:
    def test_no_numpy_imports_in_production_modules(self):
        paths = (
            list((_REPO_ROOT / "calcore").glob("*.py"))
            + list((_REPO_ROOT / "calibrator").glob("*.py"))
            + [_REPO_ROOT / "server.py", _REPO_ROOT / "cli.py"]
        )
        offenders = []
        for path in paths:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "numpy" or alias.name.startswith("numpy."):
                            offenders.append(f"{path.name}:{node.lineno}")
                elif (
                    isinstance(node, ast.ImportFrom)
                    and node.module
                    and (node.module == "numpy" or node.module.startswith("numpy."))
                ):
                    offenders.append(f"{path.name}:{node.lineno}")
        assert offenders == [], f"Unexpected numpy imports: {offenders}"

    def test_numpy_not_in_required_packages_or_requirements(self):
        assert "numpy" not in REQUIRED_PACKAGES
        req_names = []
        for req_file in ("requirements.txt", "requirements-dev.txt"):
            reqs = (_REPO_ROOT / req_file).read_text(encoding="utf-8").splitlines()
            req_names.extend(
                line.split("==")[0].split(">=")[0].split("<=")[0].split("[")[0].strip().lower()
                for line in reqs
                if line.strip() and not line.strip().startswith(("#", "-"))
            )
        assert "numpy" not in req_names

    def test_guidance_and_runtime_work_when_numpy_is_unavailable(self):
        script = (
            "import sys\n"
            "sys.modules['numpy'] = None\n"
            "from calibrator.runtime import ensure_packages\n"
            "from calibrator.guidance import target_nits_for_colour, target_xy_for_colour\n"
            "from calcore.models import SDR_TARGET\n"
            "ensure_packages()\n"
            "assert target_nits_for_colour(SDR_TARGET, 'Red') == 25.5\n"
            "assert target_xy_for_colour(SDR_TARGET, 'Cyan') == (0.2246, 0.3287)\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(_REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"

    def test_ensure_packages_succeeds_without_numpy(self, monkeypatch):
        from calibrator import runtime

        monkeypatch.setitem(sys.modules, "numpy", None)
        runtime.ensure_packages()
