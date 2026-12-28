"""Regression test for issue #545 — limited-range analysis phantom errors.

When a session has signal_range="limited", the calcore pipeline must convert
limited-range codes (16-235) to full-range equivalents (0-255) before
normalizing against code_max.  Without this conversion, a perfect panel
produces phantom dE errors (e.g. dE 22.8 on code 82) and wrong gamma values.
"""

import unittest

from calcore import AnalysisConfig, Patch, analyze
from calcore.models import _normalize_code
from calcore.targets import target_xyz_for_patch


def _xy_to_xyz(y_nits: float) -> tuple:
    """Convert Y (nits) to absolute XYZ using D65 white point."""
    # D65: x=0.3127, y=0.3290 => X = Y * x/y, Z = Y * (1-x-y)/y
    return (
        y_nits * 0.3127 / 0.3290,
        y_nits,
        y_nits * (1 - 0.3127 - 0.3290) / 0.3290,
    )


class NormalizeCodeTests(unittest.TestCase):
    """Verify _normalize_code edge cases."""

    def test_full_range_unchanged(self):
        self.assertEqual(_normalize_code(0, "full"), 0)
        self.assertEqual(_normalize_code(128, "full"), 128)
        self.assertEqual(_normalize_code(255, "full"), 255)

    def test_limited_range_boundary_low(self):
        self.assertEqual(_normalize_code(0, "limited"), 0)
        self.assertEqual(_normalize_code(16, "limited"), 0)

    def test_limited_range_boundary_high(self):
        self.assertEqual(_normalize_code(235, "limited"), 255)
        self.assertEqual(_normalize_code(255, "limited"), 255)

    def test_limited_range_midpoint(self):
        # (128 - 16) * 255 / 219 = 76.85 → 77
        self.assertEqual(_normalize_code(128, "limited"), 130)

    def test_limited_range_30_percent_gray(self):
        # (82 - 16) * 255 / 219 = 76.85 → 77
        self.assertEqual(_normalize_code(82, "limited"), 77)

    def test_ten_bit_full_range_unchanged(self):
        self.assertEqual(_normalize_code(0, "full", 1023), 0)
        self.assertEqual(_normalize_code(512, "full", 1023), 512)
        self.assertEqual(_normalize_code(1023, "full", 1023), 1023)

    def test_ten_bit_limited_range_boundaries(self):
        self.assertEqual(_normalize_code(64, "limited", 1023), 0)
        self.assertEqual(_normalize_code(940, "limited", 1023), 1023)
        self.assertEqual(_normalize_code(0, "limited", 1023), 0)
        self.assertEqual(_normalize_code(1023, "limited", 1023), 1023)

    def test_ten_bit_limited_range_midpoint(self):
        # (502 - 64) * 1023 / (940 - 64) = 511.5 → 512
        self.assertEqual(_normalize_code(502, "limited", 1023), 512)
        # (721 - 64) * 1023 / 876 = 767.25 → 767
        self.assertEqual(_normalize_code(721, "limited", 1023), 767)

    def test_twelve_bit_limited_range_bounds(self):
        # 12-bit legal range is 256..3760.
        self.assertEqual(_normalize_code(255, "limited", 4095), 0)
        self.assertEqual(_normalize_code(256, "limited", 4095), 0)
        self.assertEqual(_normalize_code(3760, "limited", 4095), 4095)
        self.assertEqual(_normalize_code(4095, "limited", 4095), 4095)

    def test_limited_range_rejects_nonstandard_code_max(self):
        for code_max in (0, -1, 100, 1022):
            with self.assertRaises(ValueError):
                _normalize_code(512, "limited", code_max)


class TenBitLimitedRangeTests(unittest.TestCase):
    """Verify 10-bit full and limited code-to-stimulus math end to end."""

    PEAK = 100.0
    GAMMA = 2.2

    def _limited_code(self, pct: float) -> int:
        return round(64 + pct / 100.0 * (940 - 64))

    def _perfect_limited_patch(self, code: int) -> Patch:
        # Independent expected stimulus: (code - 64) / (940 - 64).
        n = min(1.0, max(0.0, (code - 64) / (940 - 64)))
        y = n ** self.GAMMA * self.PEAK
        return Patch(
            label=str(code),
            r_target=code, g_target=code, b_target=code,
            meas_xyz=_xy_to_xyz(y),
            meas_yxy=(y, 0.3127, 0.3290),
            kind="grayscale",
        )

    def test_ten_bit_limited_sat_buckets(self):
        red_100 = Patch("red", 940, 0, 0, (19.6, 20.0, 8.0), kind="color")
        self.assertEqual(red_100.sat_bucket(1023, "limited"), "100")
        red_75 = Patch("red75", self._limited_code(75), 0, 0, (19.6, 20.0, 8.0), kind="color")
        self.assertEqual(red_75.sat_bucket(1023, "limited"), "75")

    def test_ten_bit_limited_target_matches_full_equivalent(self):
        from calcore.colour import D65_xy

        limited_patch = Patch("502", 502, 502, 502, (5.0, 5.0, 5.0), kind="grayscale")
        full_patch = Patch("512", 512, 512, 512, (5.0, 5.0, 5.0), kind="grayscale")
        cfg_limited = AnalysisConfig(
            mode="sdr", eotf="gamma22", target_space="bt709",
            code_max=1023, signal_range="limited",
        )
        cfg_full = AnalysisConfig(
            mode="sdr", eotf="gamma22", target_space="bt709",
            code_max=1023, signal_range="full",
        )
        target_limited = target_xyz_for_patch(
            limited_patch, 1023, cfg_limited, 100.0, 0.0, D65_xy
        )
        target_full = target_xyz_for_patch(
            full_patch, 1023, cfg_full, 100.0, 0.0, D65_xy
        )
        for i in range(3):
            self.assertAlmostEqual(target_limited[i], target_full[i], places=4)

    def test_perfect_ten_bit_limited_sdr_panel_has_no_phantom_error(self):
        codes = [64] + [self._limited_code(p) for p in range(5, 100, 10)] + [940]
        patches = [self._perfect_limited_patch(c) for c in codes]
        cfg = AnalysisConfig(
            mode="sdr", eotf="gamma22", target_space="bt709",
            code_max=1023, signal_range="limited",
        )
        summary = analyze(patches, cfg)

        self.assertLess(summary.grayscale_avg_de, 0.5)
        self.assertLess(summary.grayscale_max_de, 1.0)
        self.assertAlmostEqual(summary.gamma_midtones, 2.2, delta=0.1)

    def test_perfect_ten_bit_limited_hdr_pq_panel_has_no_phantom_error(self):
        from calcore.eotf import pq_target_nits

        peak = 1000.0
        codes = [64] + [self._limited_code(p) for p in range(5, 100, 10)] + [940]
        patches = []
        for code in codes:
            n = min(1.0, max(0.0, (code - 64) / (940 - 64)))
            y = pq_target_nits(n, peak)
            patches.append(Patch(
                label=str(code),
                r_target=code, g_target=code, b_target=code,
                meas_xyz=_xy_to_xyz(y),
                meas_yxy=(y, 0.3127, 0.3290),
                kind="grayscale",
            ))
        cfg = AnalysisConfig(
            mode="hdr", eotf="pq", target_space="bt709",
            code_max=1023, signal_range="limited",
        )
        summary = analyze(patches, cfg)

        self.assertLess(summary.grayscale_avg_de, 0.5)
        self.assertLess(summary.grayscale_max_de, 1.0)
        self.assertIsNotNone(summary.pq_err_midtones)
        self.assertAlmostEqual(summary.pq_err_midtones, 0.0, delta=0.1)

    def test_perfect_ten_bit_full_sdr_panel_has_no_phantom_error(self):
        codes = [0] + [round(p / 100.0 * 1023) for p in range(10, 100, 10)] + [1023]
        patches = []
        for code in codes:
            n = code / 1023.0
            y = n ** self.GAMMA * self.PEAK
            patches.append(Patch(
                label=str(code),
                r_target=code, g_target=code, b_target=code,
                meas_xyz=_xy_to_xyz(y),
                meas_yxy=(y, 0.3127, 0.3290),
                kind="grayscale",
            ))
        cfg = AnalysisConfig(
            mode="sdr", eotf="gamma22", target_space="bt709",
            code_max=1023, signal_range="full",
        )
        summary = analyze(patches, cfg)

        self.assertLess(summary.grayscale_avg_de, 0.5)
        self.assertAlmostEqual(summary.gamma_midtones, 2.2, delta=0.1)


class LimitedRangeAnalysisGammaTests(unittest.TestCase):
    """Verify limited-range analysis on a perfect gamma-2.2 panel.

    Uses gamma EOTF (Y = n^2.2 * peak) which is simpler than bt1886 and avoids
    black-floor degeneration issues in single-patch scenarios.
    """

    PEAK = 100.0
    GAMMA = 2.2

    def _perfect_y(self, code: int, signal_range: str) -> float:
        normed = _normalize_code(code, signal_range)
        n = normed / 255.0
        return n ** self.GAMMA * self.PEAK

    def _perfect_patch(self, code: int, signal_range: str) -> Patch:
        y = self._perfect_y(code, signal_range)
        xyz = _xy_to_xyz(y)
        return Patch(
            label=str(code),
            r_target=code, g_target=code, b_target=code,
            meas_xyz=xyz,
            meas_yxy=(y, 0.3127, 0.3290),
            kind="grayscale",
        )

    def _make_ramp(self, signal_range: str):
        """Create a 15-step grayscale ramp across the valid code range.

        Must include codes 16 (black) and 235 (white) so that measured_peak_y
        derived by analyze() equals PEAK=100, matching our pre-computed targets.
        """
        codes = [16] + list(range(36, 235, 15)) + [235]
        return [self._perfect_patch(c, signal_range) for c in codes]

    def test_perfect_limited_range_sdr_avg_de_near_zero(self):
        """Limited-range SDR on a perfect panel: avg dE < 0.5."""
        patches = self._make_ramp("limited")
        cfg = AnalysisConfig(
            mode="sdr", eotf="gamma22", target_space="bt709",
            code_max=255, signal_range="limited",
        )
        summary = analyze(patches, cfg)

        self.assertLess(summary.grayscale_avg_de if summary.grayscale_avg_de is not None else 999.0, 0.5)
        self.assertLess(summary.grayscale_max_de if summary.grayscale_max_de is not None else 999.0, 1.0)
        self.assertEqual(summary.grayscale_over_3, 0)

    def test_perfect_limited_range_sdr_gamma_near_target(self):
        """Limited-range SDR on a perfect panel: gamma ≈ 2.2."""
        patches = self._make_ramp("limited")
        cfg = AnalysisConfig(
            mode="sdr", eotf="gamma22", target_space="bt709",
            code_max=255, signal_range="limited",
        )
        summary = analyze(patches, cfg)

        gamma = summary.gamma_midtones
        self.assertIsNotNone(gamma)
        self.assertAlmostEqual(gamma, 2.2, delta=0.1)

    def test_perfect_full_range_still_works(self):
        """Full-range sessions continue to produce correct results."""
        codes = [0] + list(range(20, 255, 20)) + [255]
        patches = [self._perfect_patch(c, "full") for c in codes]
        cfg = AnalysisConfig(
            mode="sdr", eotf="gamma22", target_space="bt709",
            code_max=255, signal_range="full",
        )
        summary = analyze(patches, cfg)

        self.assertLess(summary.grayscale_avg_de if summary.grayscale_avg_de is not None else 999.0, 0.5)
        self.assertEqual(summary.grayscale_over_3, 0)

    def test_default_signal_range_is_full(self):
        """AnalysisConfig without signal_range defaults to 'full'."""
        cfg = AnalysisConfig(mode="sdr", eotf="gamma22", target_space="bt709")
        self.assertEqual(cfg.signal_range, "full")

    def test_invalid_signal_range_rejected(self):
        """AnalysisConfig rejects invalid signal_range values."""
        with self.assertRaises(ValueError):
            AnalysisConfig(signal_range="invalid")


class LimitedRangeTargetXYZTests(unittest.TestCase):
    """Verify target_xyz_for_patch handles limited-range correctly."""

    def test_target_xyz_matches_full_range_equivalent(self):
        """A limited-range code should produce the same target XYZ as its
        full-range equivalent after normalization."""
        from calcore.colour import D65_xy

        limited_patch = Patch(
            "82", 82, 82, 82, (5.0, 5.0, 5.0), kind="grayscale"
        )
        full_patch = Patch(
            "77", 77, 77, 77, (5.0, 5.0, 5.0), kind="grayscale"
        )

        cfg_limited = AnalysisConfig(
            mode="sdr", eotf="gamma22", target_space="bt709",
            code_max=255, signal_range="limited",
        )
        cfg_full = AnalysisConfig(
            mode="sdr", eotf="gamma22", target_space="bt709",
            code_max=255, signal_range="full",
        )

        target_limited = target_xyz_for_patch(
            limited_patch, 255, cfg_limited, 100.0, 0.0, D65_xy
        )
        target_full = target_xyz_for_patch(
            full_patch, 255, cfg_full, 100.0, 0.0, D65_xy
        )

        for i in range(3):
            self.assertAlmostEqual(
                target_limited[i], target_full[i], places=4,
                msg=f"XYZ component {i} mismatch: "
                    f"{target_limited[i]} vs {target_full[i]}"
            )


class LimitedRangeSatBucketTests(unittest.TestCase):
    """Verify sat_bucket handles limited-range color patches correctly."""

    def test_limited_range_full_saturation_buckets_100(self):
        """Pure red at limited-range white (235,0,0) should bucket as '100'."""
        patch = Patch(
            "red", r_target=235, g_target=0, b_target=0,
            meas_xyz=(19.6, 20.0, 8.0), kind="color",
        )
        self.assertEqual(patch.sat_bucket(255, "limited"), "100")

    def test_full_range_full_saturation_buckets_100(self):
        """Pure red at full-range white (255,0,0) should still bucket as '100'."""
        patch = Patch(
            "red", r_target=255, g_target=0, b_target=0,
            meas_xyz=(19.6, 20.0, 8.0), kind="color",
        )
        self.assertEqual(patch.sat_bucket(255, "full"), "100")

    def test_limited_range_75_percent_saturation(self):
        """A color with max channel at ~75% should bucket as '75'."""
        # Limited-range 75%: (176-16)*255/219 ≈ 183
        patch = Patch(
            "75pct", r_target=176, g_target=0, b_target=0,
            meas_xyz=(19.6, 20.0, 8.0), kind="color",
        )
        self.assertEqual(patch.sat_bucket(255, "limited"), "75")


class SessionToAnalysisConfigTests(unittest.TestCase):
    """Verify _session_to_analysis_config threads signal_range correctly."""

    def test_session_without_signal_range_defaults_to_full(self):
        """Sessions created before signal_range existed fall back to 'full'."""
        from server import _session_to_analysis_config

        session = {
            "mode": "SDR",
            "code_scale": "8bit",
            "target": type("T", (), {"eotf": "BT.1886", "gamut": "bt709"})(),
        }
        cfg = _session_to_analysis_config(session)
        self.assertEqual(cfg.signal_range, "full")
        self.assertEqual(cfg.code_max, 255)

    def test_session_with_limited_signal_range(self):
        """Limited-range sessions produce signal_range='limited' in config."""
        from server import _session_to_analysis_config

        session = {
            "mode": "SDR",
            "code_scale": "8bit",
            "signal_range": "limited",
            "target": type("T", (), {"eotf": "BT.1886", "gamut": "bt709"})(),
        }
        cfg = _session_to_analysis_config(session)
        self.assertEqual(cfg.signal_range, "limited")
        self.assertEqual(cfg.code_max, 255)

    def test_session_with_full_signal_range_10bit(self):
        """Full-range 10-bit HDR session: code_max=1023, signal_range='full'."""
        from server import _session_to_analysis_config

        session = {
            "mode": "HDR10",
            "code_scale": "10bit",
            "signal_range": "full",
            "target": type("T", (), {"eotf": "PQ (ST.2084)", "gamut": "bt2020"})(),
        }
        cfg = _session_to_analysis_config(session)
        self.assertEqual(cfg.signal_range, "full")
        self.assertEqual(cfg.code_max, 1023)


if __name__ == "__main__":
    unittest.main()
