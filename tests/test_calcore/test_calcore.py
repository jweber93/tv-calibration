import json
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

import cli
from calcore import (
    AnalysisConfig,
    Patch,
    SessionState,
    Summary,
    analyze,
    determine_phase,
    parse_measurement_csv,
)
from calcore.targets import target_xyz_for_patch
from calcore.llm import _resolve_endpoint, parse_adjustment_plan, build_llm_prompt
from calcore.phase import check_cms_regression


class ParseMeasurementCsvTests(unittest.TestCase):
    def test_parses_header_csv_with_xyz_columns(self):
        csv_text = textwrap.dedent(
            """\
            r_target,g_target,b_target,x,y,z
            1023,1023,1023,95.047,100.0,108.883
            768,0,0,31.844,13.135,0.933
            """
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "measurements.csv"
            path.write_text(csv_text, encoding="utf-8")

            patches = parse_measurement_csv(str(path))

        self.assertEqual(len(patches), 2)
        self.assertEqual(patches[0].kind, "grayscale")
        self.assertEqual(patches[1].kind, "color")
        self.assertEqual(patches[1].meas_xyz, (31.844, 13.135, 0.933))

    def test_parses_raw_rows_with_yxy_columns(self):
        csv_text = textwrap.dedent(
            """\
            1,1023,1023,1023,100,0.3127,0.3290
            2,768,0,0,21.0,0.6400,0.3300
            """
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "measurements.csv"
            path.write_text(csv_text, encoding="utf-8")

            patches = parse_measurement_csv(str(path), format="xyY")

        self.assertEqual(len(patches), 2)
        self.assertEqual(patches[0].meas_yxy, (100.0, 0.3127, 0.3290))
        self.assertIsNotNone(patches[1].meas_xyz)


class AnalyzeTests(unittest.TestCase):
    def test_analyze_returns_expected_summary_for_near_target_data(self):
        patches = [
            Patch("0,0,0", 0, 0, 0, (0.0, 0.0, 0.0), kind="grayscale"),
            Patch(
                "512,512,512",
                512,
                512,
                512,
                (19.609, 20.633, 22.469),
                kind="grayscale",
            ),
            Patch(
                "1023,1023,1023",
                1023,
                1023,
                1023,
                (95.047, 100.0, 108.883),
                kind="grayscale",
            ),
            Patch(
                "768,0,0",
                768,
                0,
                0,
                # EOTF-linearized target for a 75%-signal (768/1023) red patch
                # under gamma 2.2 (issue #604) — not the raw-signal XYZ.
                (21.947105836855492, 11.316476646700588, 1.0287706526265932),
                kind="color",
            ),
            Patch(
                "0,768,0",
                0,
                768,
                0,
                (19.030350229884174, 38.06070045976835, 6.343450076628058),
                kind="color",
            ),
        ]

        summary = analyze(
            patches,
            AnalysisConfig(mode="sdr", eotf="gamma22", target_space="bt709"),
        )

        self.assertEqual(summary.meta["patch_count"], 5)
        self.assertLess(summary.grayscale_avg_de or 999.0, 0.5)
        # Note: "x or 999.0" would misfire here since a perfectly EOTF-linearized
        # target/measurement pair legitimately yields dE == 0.0 (falsy).
        self.assertIsNotNone(summary.color_75_avg_de)
        self.assertLess(summary.color_75_avg_de, 1.0)
        self.assertLess(abs((summary.gamma_midtones or 0.0) - 2.2), 0.1)
        self.assertEqual(summary.grayscale_over_3, 0)

    def test_analyze_raises_for_empty_patch_list(self):
        with self.assertRaisesRegex(ValueError, "No valid patches found"):
            analyze([], AnalysisConfig())

    def test_analyze_raises_for_invalid_code_max_zero(self):
        with self.assertRaisesRegex(ValueError, "code_max must be positive"):
            AnalysisConfig(code_max=0)

    def test_analyze_raises_for_invalid_code_max_negative(self):
        with self.assertRaisesRegex(ValueError, "code_max must be positive"):
            AnalysisConfig(code_max=-100)

    def test_target_xyz_for_patch_raises_for_invalid_code_max(self):
        patch = Patch("512,512,512", 512, 512, 512, (19.609, 20.633, 22.469), kind="grayscale")
        cfg = AnalysisConfig(mode="sdr", eotf="gamma22", target_space="bt709")
        
        with self.assertRaisesRegex(ValueError, "Invalid code_max"):
            target_xyz_for_patch(patch, 0, cfg, 100.0, 0.0)
        
        with self.assertRaisesRegex(ValueError, "Invalid code_max"):
            target_xyz_for_patch(patch, -100, cfg, 100.0, 0.0)

    def test_analyze_skips_gamma_log_when_relative_luminance_is_zero(self):
        patches = [
            Patch("0,0,0", 0, 0, 0, (0.0, 0.0, 0.0), kind="grayscale"),
            Patch("512,512,512", 512, 512, 512, (0.0, 0.0, 0.0), kind="grayscale"),
            Patch(
                "1023,1023,1023",
                1023,
                1023,
                1023,
                (95.047, 100.0, 108.883),
                kind="grayscale",
            ),
        ]

        summary = analyze(
            patches,
            AnalysisConfig(mode="sdr", eotf="gamma22", target_space="bt709"),
        )

        self.assertIsNone(summary.grayscale_rows[1]["gamma"])
        self.assertIsNone(summary.gamma_midtones)

    def test_analyze_color_de_is_zero_for_perfect_display_at_any_peak(self):
        # Issue #603: color-patch targets were compared on a fixed 100-nit
        # scale while grayscale targets scaled by the measured peak. A
        # perfectly calibrated display at any peak other than 100 nits
        # reported large, false color dE. Reproduce a flawless BT.709 SDR
        # display at several peaks and confirm color dE stays ~0.
        from calcore.spaces import BT709_RGB_TO_XYZ

        gamma = 2.2

        def ideal_xyz(r, g, b, peak, code_max=255):
            lin = [(c / code_max) ** gamma for c in (r, g, b)]
            return tuple(
                sum(BT709_RGB_TO_XYZ[row][i] * lin[i] for i in range(3)) * peak
                for row in range(3)
            )

        for peak in (100.0, 120.0, 300.0, 1000.0):
            with self.subTest(peak=peak):
                grays = (0, 64, 128, 191, 255)
                patches = [
                    Patch(f"{c},{c},{c}", c, c, c, ideal_xyz(c, c, c, peak), kind="grayscale")
                    for c in grays
                ]
                patches += [
                    Patch("255,0,0", 255, 0, 0, ideal_xyz(255, 0, 0, peak), kind="color"),
                    Patch("0,255,0", 0, 255, 0, ideal_xyz(0, 255, 0, peak), kind="color"),
                    Patch("0,0,255", 0, 0, 255, ideal_xyz(0, 0, 255, peak), kind="color"),
                ]

                summary = analyze(
                    patches,
                    AnalysisConfig(
                        mode="sdr", eotf="gamma22", target_space="bt709", code_max=255
                    ),
                )

                self.assertLess(summary.grayscale_avg_de or 999.0, 0.5)
                self.assertLess(summary.color_100_avg_de or 999.0, 0.5)
                for row in summary.color_rows:
                    self.assertLess(row["dE2000"], 0.5)

    def test_analyze_75pct_color_de_is_zero_for_perfect_display(self):
        # Issue #604: target_xyz_for_patch() fed gamma/PQ/BT.1886-encoded
        # signal RGB straight into the linear-light RGB->XYZ matrix for color
        # patches, only applying the session EOTF for grayscale. A 100%
        # patch is unaffected (signal == linear at the top of the range),
        # but a 75% patch's target luminance was badly inflated. Reproduce a
        # flawless display's 75% R/G/B patches (measured XYZ computed from
        # the *linearized* signal, independently of target_xyz_for_patch)
        # for each supported EOTF and confirm color_75_avg_de stays ~0.
        from calcore.eotf import bt1886_eotf, gamma_eotf, pq_target_nits
        from calcore.spaces import BT2020_RGB_TO_XYZ, BT709_RGB_TO_XYZ

        code_max = 255

        def ideal_xyz(matrix, lin_fracs, peak):
            return tuple(
                peak * sum(matrix[row][i] * lin_fracs[i] for i in range(3))
                for row in range(3)
            )

        cases = [
            # (eotf, mode, target_space, matrix, peak, black_y)
            ("gamma22", "sdr", "bt709", BT709_RGB_TO_XYZ, 100.0, 0.0),
            ("bt1886", "sdr", "bt709", BT709_RGB_TO_XYZ, 100.0, 0.05),
            ("pq", "hdr", "bt2020", BT2020_RGB_TO_XYZ, 1000.0, 0.0),
        ]

        for eotf, mode, target_space, matrix, peak, black_y in cases:
            with self.subTest(eotf=eotf):

                def lin_frac(n, eotf=eotf, peak=peak, black_y=black_y):
                    if eotf == "gamma22":
                        return gamma_eotf(n, gamma=2.2)
                    if eotf == "bt1886":
                        return bt1886_eotf(n, 1.0, black_y / peak, gamma=2.2)
                    return pq_target_nits(n, peak) / peak

                def gray_patch(code, peak=peak):
                    y = lin_frac(code / code_max) * peak
                    return Patch(str(code), code, code, code, (0.0, y, 0.0), kind="grayscale")

                def color_patch(label, r, g, b, matrix=matrix, peak=peak):
                    lin = [lin_frac(c / code_max) for c in (r, g, b)]
                    return Patch(label, r, g, b, ideal_xyz(matrix, lin, peak), kind="color")

                patches = [gray_patch(0), gray_patch(code_max)]
                patches += [
                    color_patch("191,0,0", 191, 0, 0),
                    color_patch("0,191,0", 0, 191, 0),
                    color_patch("0,0,191", 0, 0, 191),
                ]

                summary = analyze(
                    patches,
                    AnalysisConfig(
                        mode=mode, eotf=eotf, target_space=target_space, code_max=code_max
                    ),
                )

                # A perfect display's linearized 75% patches legitimately give
                # dE == 0.0 (falsy), so check for None explicitly rather than
                # using the "x or 999.0" pattern.
                self.assertIsNotNone(summary.color_75_avg_de)
                self.assertLess(summary.color_75_avg_de, 0.5)

    def test_target_xyz_for_patch_falls_back_to_100_peak_when_measured_peak_missing(self):
        # PR #612 review: measured_peak_y can be None or 0.0 (e.g. no
        # grayscale patches measured yet). Confirm target_xyz_for_patch
        # doesn't raise (no ZeroDivisionError from the color EOTF-linearize
        # path) and falls back to the same 100.0 peak used elsewhere.
        patch = Patch("191,0,0", 191, 0, 0, (0.0, 0.0, 0.0), kind="color")
        cfg = AnalysisConfig(mode="sdr", eotf="gamma22", target_space="bt709", code_max=255)
        xyz_explicit_100 = target_xyz_for_patch(patch, 255, cfg, 100.0, 0.0)

        for missing_peak in (None, 0.0):
            with self.subTest(measured_peak_y=missing_peak):
                xyz_missing = target_xyz_for_patch(patch, 255, cfg, missing_peak, 0.0)
                for i in range(3):
                    self.assertAlmostEqual(xyz_missing[i], xyz_explicit_100[i], places=6)

    def test_linear_fraction_of_peak_guards_against_none_mode_and_eotf(self):
        # PR #612 review: cfg.mode / cfg.eotf must not be assumed non-None —
        # _linear_fraction_of_peak() calls .lower() on both, which would
        # raise AttributeError on a malformed config without a guard.
        patch = Patch("128,128,128", 128, 128, 128, (0.0, 0.0, 0.0), kind="grayscale")
        cfg = AnalysisConfig(target_space="bt709", code_max=255)
        cfg.mode = None
        cfg.eotf = None

        xyz = target_xyz_for_patch(patch, 255, cfg, 100.0, 0.0)
        self.assertIsInstance(xyz, tuple)

    def test_color_75_fix_unlocks_cms_to_verify_phase_gate(self):
        # PR #612 review: prove the fix's real-world effect, not just that
        # dE is small in isolation. Before #604 was fixed, a perfectly
        # calibrated display's 75% color patches reported dE ~6.67, which
        # failed determine_phase()'s color_ok <= 3.0 gate (calcore/phase.py)
        # and stuck a flawless display in the "cms" phase forever.
        from calcore.eotf import gamma_eotf
        from calcore.spaces import BT709_RGB_TO_XYZ

        code_max = 255
        peak = 100.0
        gamma = 2.2

        def lin(n):
            return gamma_eotf(n, gamma=gamma)

        def ideal_xyz(r, g, b):
            # BT709_RGB_TO_XYZ is normalized so (1,1,1) maps to the D65
            # white point at Y=100; reusing it for r==g==b grayscale patches
            # gives the same XYZ target_xyz_for_patch derives via xyY_to_xyz.
            lin_rgb = [lin(c / code_max) for c in (r, g, b)]
            return tuple(
                peak * sum(BT709_RGB_TO_XYZ[row][i] * lin_rgb[i] for i in range(3))
                for row in range(3)
            )

        def gray_patch(code):
            return Patch(str(code), code, code, code, ideal_xyz(code, code, code), kind="grayscale")

        def color_patch(label, r, g, b):
            return Patch(label, r, g, b, ideal_xyz(r, g, b), kind="color")

        patches = [gray_patch(0), gray_patch(code_max), color_patch("191,0,0", 191, 0, 0)]

        summary = analyze(
            patches,
            AnalysisConfig(mode="sdr", eotf="gamma22", target_space="bt709", code_max=code_max),
        )

        self.assertEqual(determine_phase(summary, "cms"), "verify")

    def test_bt1886_partial_subset_without_zero_patch_avoids_midtone_black_floor(self):
        # Issue #700: analyze() derived confirmed-black floor (n <= 0.5%) for
        # the gamma fit, but still passed raw min(gray_measured_y) to
        # target_xyz_for_patch(). On a partial BT.1886 sweep with no 0% patch
        # (e.g. 20/40/60/80/100%), the 20% midtone luminance was fed into
        # bt1886_eotf as lb, lifting every target and producing false dE ~6.5+.
        from calcore.colour import D65_xy, xyY_to_xyz
        from calcore.eotf import bt1886_eotf

        cfg = AnalysisConfig(mode="sdr", eotf="bt1886", target_space="bt709", code_max=100)
        peak = 100.0
        gamma = 2.2

        def make_ramp(codes, lb):
            out = []
            for code in codes:
                y = bt1886_eotf(code / 100.0, peak, lb, gamma)
                xyz = xyY_to_xyz(D65_xy[0], D65_xy[1], y)
                out.append(
                    Patch(
                        f"{code}%",
                        code,
                        code,
                        code,
                        xyz,
                        (y, D65_xy[0], D65_xy[1]),
                        kind="grayscale",
                    )
                )
            return out

        # Perfect BT.1886 panels whose true black floor is negligible (0.0 and
        # 0.005 nits): without a 0% patch, targets fall back to lb=0.0 rather
        # than the 20% midtone (~2.9–3.2 nits), keeping avg dE < 0.5.
        for lb in (0.0, 0.005):
            with self.subTest(lb=lb):
                subset = analyze(make_ramp((20, 40, 60, 80, 100), lb), cfg)
                self.assertIsNotNone(subset.grayscale_avg_de)
                self.assertLess(subset.grayscale_avg_de, 0.5)
                self.assertEqual(subset.grayscale_over_3, 0)

        # Exact issue #700 failure scenario (Lw=100, Lb=0.05, gamma=2.2):
        # full 0-100% ramp tracks BT.1886 exactly (avg dE == 0.0); 20-100%
        # subset has no confirmed-black patch so targets must match the lb=0.0
        # fallback rather than using the 20% reading (~3.77 nits) as lb (which
        # previously gave avg dE ~6.90, max ~14.41).
        full_005 = analyze(make_ramp(range(0, 101, 10), 0.05), cfg)
        self.assertIsNotNone(full_005.grayscale_avg_de)
        self.assertLess(full_005.grayscale_avg_de, 1e-6)

        sub_005 = analyze(make_ramp((20, 40, 60, 80, 100), 0.05), cfg)
        for row, code in zip(sub_005.grayscale_rows, (20, 40, 60, 80, 100)):
            expected_y = bt1886_eotf(code / 100.0, peak, 0.0, gamma)
            self.assertAlmostEqual(row["target_xyz"][1], expected_y, places=6)
        # Raw minimum is still preserved in meta for reporting.
        self.assertAlmostEqual(
            sub_005.meta["measured_black_y"],
            bt1886_eotf(0.20, peak, 0.05, gamma),
            places=6,
        )
        # Irreducible lb=0.05 vs lb=0.0 gap is ~1.12 avg / ~2.28 max, far below
        # the buggy ~6.90 avg / ~14.41 max when 3.77 nits was used as lb.
        self.assertIsNotNone(sub_005.grayscale_avg_de)
        self.assertLess(sub_005.grayscale_avg_de, 1.5)
        self.assertLess(sub_005.grayscale_max_de, 2.5)

    def test_bt1886_partial_subset_color_targets_ignore_midtone_black_floor(self):
        # Issue #700: the color target_xyz_for_patch() call in analyze() also
        # received the unguarded min(gray_measured_y), leaking the darkest
        # midtone into zero channels of primary colors (e.g. G=0, B=0 of Red).
        from calcore.eotf import bt1886_eotf
        from calcore.spaces import BT709_RGB_TO_XYZ

        cfg = AnalysisConfig(mode="sdr", eotf="bt1886", target_space="bt709", code_max=255)
        peak = 100.0
        gamma = 2.2

        def ideal_xyz(r, g, b):
            lin = [bt1886_eotf(c / 255.0, 1.0, 0.0, gamma=gamma) for c in (r, g, b)]
            return tuple(
                peak * sum(BT709_RGB_TO_XYZ[row][i] * lin[i] for i in range(3))
                for row in range(3)
            )

        patches = [
            Patch(f"{c}", c, c, c, ideal_xyz(c, c, c), kind="grayscale")
            for c in (51, 102, 153, 204, 255)
        ] + [
            Patch("191,0,0", 191, 0, 0, ideal_xyz(191, 0, 0), kind="color"),
            Patch("0,191,0", 0, 191, 0, ideal_xyz(0, 191, 0), kind="color"),
            Patch("0,0,191", 0, 0, 191, ideal_xyz(0, 0, 191), kind="color"),
            Patch("255,0,0", 255, 0, 0, ideal_xyz(255, 0, 0), kind="color"),
        ]

        summary = analyze(patches, cfg)
        self.assertIsNotNone(summary.grayscale_avg_de)
        self.assertLess(summary.grayscale_avg_de, 0.5)
        self.assertIsNotNone(summary.color_75_avg_de)
        self.assertLess(summary.color_75_avg_de, 0.5)
        self.assertIsNotNone(summary.color_100_avg_de)
        self.assertLess(summary.color_100_avg_de, 0.5)

    def test_bt1886_confirmed_black_patch_still_used_for_targets_full_and_limited(self):
        # When a confirmed near-black patch (n <= 0.5%) IS present — either
        # code 0 in full range or code 16 in limited range — BT.1886 targets
        # must still incorporate its measured black floor.
        from calcore.colour import D65_xy, xyY_to_xyz
        from calcore.eotf import bt1886_eotf
        from calcore.models import _normalize_code

        peak = 100.0
        lb = 0.5
        gamma = 2.2

        cases = [
            ("full", 255, (0, 51, 102, 153, 204, 255)),
            ("limited", 255, (16, 60, 104, 148, 192, 235)),
        ]
        for signal_range, code_max, codes in cases:
            with self.subTest(signal_range=signal_range):
                cfg = AnalysisConfig(
                    mode="sdr",
                    eotf="bt1886",
                    target_space="bt709",
                    code_max=code_max,
                    signal_range=signal_range,
                )
                patches = []
                for code in codes:
                    n = _normalize_code(code, signal_range) / code_max
                    y = bt1886_eotf(n, peak, lb, gamma)
                    xyz = xyY_to_xyz(D65_xy[0], D65_xy[1], y)
                    patches.append(
                        Patch(
                            str(code),
                            code,
                            code,
                            code,
                            xyz,
                            (y, D65_xy[0], D65_xy[1]),
                            kind="grayscale",
                        )
                    )
                summary = analyze(patches, cfg)
                self.assertIsNotNone(summary.grayscale_avg_de)
                self.assertLess(summary.grayscale_avg_de, 1e-6)
                self.assertAlmostEqual(summary.gamma_midtones, gamma, places=2)


class DeterminePhaseTests(unittest.TestCase):
    def make_summary(self, **overrides):
        # Default grayscale values pass the tightened threshold (avg < 0.5, max < 1.0)
        base = dict(
            grayscale_avg_de=0.4,
            grayscale_max_de=0.8,
            grayscale_over_3=0,
            gamma_midtones=2.2,
            pq_err_midtones=None,
            color_75_avg_de=2.0,
            color_75_max_de=2.5,
            color_75_chroma_avg=1.0,
            color_100_avg_de=2.0,
            color_100_max_de=2.5,
            color_100_chroma_avg=1.0,
            grayscale_rows=[],
            color_rows=[{"bucket": "75"}],
            meta={},
        )
        base.update(overrides)
        return Summary(**base)

    def test_baseline_advances_to_wb(self):
        self.assertEqual(determine_phase(self.make_summary(), "baseline"), "wb")

    def test_wb_advances_to_cms_when_gray_and_eotf_are_good(self):
        self.assertEqual(determine_phase(self.make_summary(), "wb"), "cms")

    def test_cms_advances_to_verify_when_color_is_good(self):
        self.assertEqual(determine_phase(self.make_summary(), "cms"), "verify")

    def test_wb_stays_mpwb_when_grayscale_needs_more_work(self):
        summary = self.make_summary(grayscale_avg_de=2.5, grayscale_max_de=3.5)
        self.assertEqual(determine_phase(summary, "wb"), "mpwb")

    # Tightened threshold boundary tests (#98)
    def test_wb_advances_to_cms_at_tightened_threshold(self):
        # avg=0.4 (< 0.5) and max=0.8 (< 1.0) → should unlock CMS
        summary = self.make_summary(grayscale_avg_de=0.4, grayscale_max_de=0.8)
        self.assertEqual(determine_phase(summary, "wb"), "cms")

    def test_wb_stays_mpwb_just_above_avg_threshold(self):
        # avg=0.6 (>= 0.5) → should remain mpwb even if max is fine
        summary = self.make_summary(grayscale_avg_de=0.6, grayscale_max_de=0.8)
        self.assertEqual(determine_phase(summary, "wb"), "mpwb")

    def test_wb_stays_mpwb_just_above_max_threshold(self):
        # avg passes but max=1.1 (>= 1.0) → should remain mpwb
        summary = self.make_summary(grayscale_avg_de=0.4, grayscale_max_de=1.1)
        self.assertEqual(determine_phase(summary, "wb"), "mpwb")


class CheckCmsRegressionTests(unittest.TestCase):
    def make_summary(self, grayscale_avg_de):
        return Summary(
            grayscale_avg_de=grayscale_avg_de,
            grayscale_max_de=0.5,
            grayscale_over_3=0,
            gamma_midtones=2.2,
            pq_err_midtones=None,
            color_75_avg_de=None,
            color_75_max_de=None,
            color_75_chroma_avg=None,
            color_100_avg_de=None,
            color_100_max_de=None,
            color_100_chroma_avg=None,
            grayscale_rows=[],
            color_rows=[],
            meta={},
        )

    def test_no_regression_returns_none(self):
        # baseline 0.3, current 0.4 — delta 0.1 < threshold 0.3
        summary = self.make_summary(grayscale_avg_de=0.4)
        self.assertIsNone(check_cms_regression(summary, baseline_de=0.3))

    def test_regression_above_threshold_returns_warning(self):
        # baseline 0.3, current 0.7 — delta 0.4 > threshold 0.3
        summary = self.make_summary(grayscale_avg_de=0.7)
        result = check_cms_regression(summary, baseline_de=0.3)
        self.assertIsNotNone(result)
        self.assertIn("re-run White Balance", result)

    def test_none_grayscale_de_returns_none(self):
        summary = self.make_summary(grayscale_avg_de=None)
        self.assertIsNone(check_cms_regression(summary, baseline_de=0.3))


class SweepGateTests(unittest.TestCase):
    """Tests for the partial-sweep LLM gate (#97)."""

    def make_summary(self, measured_patch_count=0, expected_patch_count=None):
        return Summary(
            grayscale_avg_de=0.4,
            grayscale_max_de=0.8,
            grayscale_over_3=0,
            gamma_midtones=2.2,
            pq_err_midtones=None,
            color_75_avg_de=None,
            color_75_max_de=None,
            color_75_chroma_avg=None,
            color_100_avg_de=None,
            color_100_max_de=None,
            color_100_chroma_avg=None,
            grayscale_rows=[],
            color_rows=[],
            meta={},
            measured_patch_count=measured_patch_count,
            expected_patch_count=expected_patch_count,
        )

    def test_partial_sweep_is_incomplete(self):
        summary = self.make_summary(measured_patch_count=3)
        self.assertFalse(summary.is_sweep_complete)

    def test_full_sweep_is_complete(self):
        summary = self.make_summary(measured_patch_count=10)
        self.assertTrue(summary.is_sweep_complete)

    def test_expected_count_gates_completion(self):
        summary = self.make_summary(measured_patch_count=8, expected_patch_count=21)
        self.assertFalse(summary.is_sweep_complete)

    def test_expected_count_unlocks_when_met(self):
        summary = self.make_summary(measured_patch_count=21, expected_patch_count=21)
        self.assertTrue(summary.is_sweep_complete)


class ParseAdjustmentPlanTests(unittest.TestCase):
    """Tests for parse_adjustment_plan (#95)."""

    VALID_JSON = json.dumps(
        {
            "adjustments": [
                {
                    "menu": "White Balance",
                    "setting": "B-Gain",
                    "from": 0,
                    "to": -3,
                    "scope": "global",
                    "reason": "Blue push at 80% lifting xy above D65 locus.",
                }
            ],
            "next_step": "rerun_grayscale",
            "confidence": 0.85,
        }
    )

    def test_parses_valid_json(self):
        plan = parse_adjustment_plan(self.VALID_JSON)
        self.assertIsNotNone(plan)
        self.assertEqual(len(plan.adjustments), 1)
        self.assertEqual(plan.adjustments[0]["setting"], "B-Gain")
        self.assertEqual(plan.next_step, "rerun_grayscale")
        self.assertAlmostEqual(plan.confidence, 0.85)

    def test_strips_markdown_fences(self):
        fenced = f"```json\n{self.VALID_JSON}\n```"
        plan = parse_adjustment_plan(fenced)
        self.assertIsNotNone(plan)
        self.assertEqual(plan.next_step, "rerun_grayscale")

    def test_returns_none_for_invalid_json(self):
        self.assertIsNone(parse_adjustment_plan("not json at all"))

    def test_returns_none_when_adjustments_missing(self):
        bad = json.dumps({"next_step": "verify", "confidence": 1.0})
        self.assertIsNone(parse_adjustment_plan(bad))

    def test_empty_adjustments_list_is_valid(self):
        empty = json.dumps(
            {"adjustments": [], "next_step": "rerun_grayscale", "confidence": 0.0}
        )
        plan = parse_adjustment_plan(empty)
        self.assertIsNotNone(plan)
        self.assertEqual(plan.adjustments, [])


class BuildLlmPromptTests(unittest.TestCase):
    """Tests for build_llm_prompt changes (#95, #96, #99)."""

    def make_summary(self):
        return Summary(
            grayscale_avg_de=0.4,
            grayscale_max_de=0.8,
            grayscale_over_3=0,
            gamma_midtones=2.2,
            pq_err_midtones=None,
            color_75_avg_de=None,
            color_75_max_de=None,
            color_75_chroma_avg=None,
            color_100_avg_de=None,
            color_100_max_de=None,
            color_100_chroma_avg=None,
            grayscale_rows=[],
            color_rows=[],
            meta={},
            measured_patch_count=10,
        )

    def test_prompt_requests_json_output(self):
        cfg = AnalysisConfig(mode="sdr", eotf="gamma22", target_space="bt709")
        prompt = build_llm_prompt(self.make_summary(), cfg, "wb")
        self.assertIn('"adjustments"', prompt)
        self.assertIn('"next_step"', prompt)
        self.assertIn('"confidence"', prompt)

    def test_tv_settings_injected_when_provided(self):
        from calcore.models import TVSettings

        cfg = AnalysisConfig(mode="sdr", eotf="gamma22", target_space="bt709")
        settings = TVSettings(two_point_wb={"R_gain": 0, "B_gain": -3})
        prompt = build_llm_prompt(self.make_summary(), cfg, "wb", tv_settings=settings)
        self.assertIn("current_tv_settings", prompt)
        self.assertIn("B_gain", prompt)

    def test_tv_schema_injected_when_provided(self):
        cfg = AnalysisConfig(mode="sdr", eotf="gamma22", target_space="bt709")
        schema = {
            "model": "Hisense U8G",
            "settings": {"gamma": {"options": [2.0, 2.2, 2.4]}},
        }
        prompt = build_llm_prompt(self.make_summary(), cfg, "wb", tv_schema=schema)
        self.assertIn("tv_settings_schema", prompt)
        self.assertIn("Hisense U8G", prompt)


class ResolveEndpointTests(unittest.TestCase):
    def test_resolve_endpoint_accepts_root_base_and_full_paths(self):
        self.assertEqual(
            _resolve_endpoint("http://localhost:4000"),
            "http://localhost:4000/v1/chat/completions",
        )
        self.assertEqual(
            _resolve_endpoint("http://localhost:4000/v1"),
            "http://localhost:4000/v1/chat/completions",
        )
        self.assertEqual(
            _resolve_endpoint("http://localhost:4000/v1/chat/completions"),
            "http://localhost:4000/v1/chat/completions",
        )


class SatBucket8BitTests(unittest.TestCase):
    """sat_bucket must normalize by code_max for 8-bit correctness (#547)."""

    def test_8bit_100_pct_saturation(self):
        """(235,16,16) with code_max=255 should bucket as '100'."""
        p = Patch("", 235, 16, 16, (0, 0, 0), kind="color")
        self.assertEqual(p.sat_bucket(255), "100")

    def test_8bit_100_pct_full_white(self):
        """(255,0,0) with code_max=255 should bucket as '100'."""
        p = Patch("", 255, 0, 0, (0, 0, 0), kind="color")
        self.assertEqual(p.sat_bucket(255), "100")

    def test_8bit_75_pct_saturation(self):
        """(192,16,16) with code_max=255 should bucket as '75' (192/255≈0.753)."""
        p = Patch("", 192, 16, 16, (0, 0, 0), kind="color")
        self.assertEqual(p.sat_bucket(255), "75")

    def test_10bit_100_pct_unchanged(self):
        """(1023,0,0) with code_max=1023 should still bucket as '100'."""
        p = Patch("", 1023, 0, 0, (0, 0, 0), kind="color")
        self.assertEqual(p.sat_bucket(1023), "100")

    def test_10bit_75_pct_unchanged(self):
        """(768,0,0) with code_max=1023 should still bucket as '75'."""
        p = Patch("", 768, 0, 0, (0, 0, 0), kind="color")
        self.assertEqual(p.sat_bucket(1023), "75")

    def test_default_code_max_1023_preserves_backward_compat(self):
        """Calling sat_bucket() with no arg uses 1023 default."""
        p = Patch("", 1023, 0, 0, (0, 0, 0), kind="color")
        self.assertEqual(p.sat_bucket(), "100")
        p2 = Patch("", 768, 0, 0, (0, 0, 0), kind="color")
        self.assertEqual(p2.sat_bucket(), "75")

    def test_grayscale_returns_gray_regardless(self):
        """Grayscale patches always return 'gray' regardless of code_max."""
        p = Patch("", 255, 255, 255, (0, 0, 0), kind="grayscale")
        self.assertEqual(p.sat_bucket(255), "gray")

    def test_other_bucket_for_low_saturation(self):
        """Low-saturation colors at any bit depth bucket as 'other'."""
        p = Patch("", 128, 128, 0, (0, 0, 0), kind="color")
        self.assertEqual(p.sat_bucket(255), "other")

    def test_analyze_on_8bit_cms_populates_color_100(self):
        """analyze() with 8-bit CMS patches must populate color_100_* fields."""
        patches = [
            Patch("0,0,0", 0, 0, 0, (0.0, 0.0, 0.0), kind="grayscale"),
            Patch("255,255,255", 255, 255, 255, (95.047, 100.0, 108.883), kind="grayscale"),
            Patch("235,16,16", 235, 16, 16, (30.92856, 15.947926, 1.4498115), kind="color"),
            Patch("16,235,16", 16, 235, 16, (26.8188255, 53.637651, 8.9396085), kind="color"),
            Patch("16,16,235", 16, 16, 235, (1.4498115, 8.9396085, 26.8188255), kind="color"),
        ]
        cfg = AnalysisConfig(mode="sdr", eotf="gamma22", target_space="bt709", code_max=255)
        summary = analyze(patches, cfg)
        self.assertIsNotNone(summary.color_100_avg_de)
        self.assertIsNotNone(summary.color_100_max_de)
        self.assertIsNotNone(summary.color_100_chroma_avg)
        # All color patches should be in "100" bucket at 8-bit
        for row in summary.color_rows:
            self.assertEqual(row["bucket"], "100")

    def test_analyze_on_8bit_uniform_grayscale_has_null_color(self):
        """analyze() with only grayscale patches should have null color fields."""
        patches = [
            Patch("0,0,0", 0, 0, 0, (0.0, 0.0, 0.0), kind="grayscale"),
            Patch("255,255,255", 255, 255, 255, (95.047, 100.0, 108.883), kind="grayscale"),
        ]
        cfg = AnalysisConfig(mode="sdr", eotf="gamma22", target_space="bt709", code_max=255)
        summary = analyze(patches, cfg)
        self.assertIsNone(summary.color_75_avg_de)
        self.assertIsNone(summary.color_100_avg_de)


class WatchTests(unittest.TestCase):
    def test_watch_does_not_advance_mtime_when_run_fails(self):
        state = SessionState()
        csv_path = Path("/tmp/measurements.csv")
        state_path = Path("/tmp/state.json")

        with (
            mock.patch("cli.run_once", side_effect=RuntimeError("boom")),
            mock.patch("cli.save_state") as save_state_mock,
            mock.patch("cli.time.sleep", side_effect=KeyboardInterrupt),
            mock.patch("pathlib.Path.stat", return_value=mock.Mock(st_mtime=123.0)),
        ):
            with self.assertRaises(KeyboardInterrupt):
                cli.watch(csv_path, state_path, state, interval=0)

        self.assertEqual(state.last_mtime, 0.0)
        save_state_mock.assert_not_called()


class LlmResponseEdgeCasesTests(unittest.TestCase):
    """Tests for LLM response edge cases (#132)."""

    def test_parse_adjustment_plan_missing_adjustments_key(self):
        data = json.dumps({"next_step": "verify", "confidence": 1.0})
        result = parse_adjustment_plan(data)
        self.assertIsNone(result)

    def test_parse_adjustment_plan_missing_next_step(self):
        data = json.dumps({"adjustments": [], "confidence": 0.5})
        result = parse_adjustment_plan(data)
        self.assertIsNone(result)

    def test_parse_adjustment_plan_missing_confidence(self):
        data = json.dumps({"adjustments": [], "next_step": "verify"})
        result = parse_adjustment_plan(data)
        self.assertIsNotNone(result)
        self.assertEqual(result.confidence, 0.5)

    def test_parse_adjustment_plan_empty_string(self):
        result = parse_adjustment_plan("")
        self.assertIsNone(result)

    def test_parse_adjustment_plan_whitespace_only(self):
        result = parse_adjustment_plan("   \n\t  ")
        self.assertIsNone(result)

    def test_parse_adjustment_plan_null_in_response(self):
        data = json.dumps(
            {"adjustments": [], "next_step": "verify", "confidence": None}
        )
        result = parse_adjustment_plan(data)
        self.assertIsNotNone(result)
        self.assertEqual(result.confidence, 0.5)

    def test_parse_adjustment_plan_adjustments_not_list(self):
        data = json.dumps(
            {"adjustments": "not a list", "next_step": "verify", "confidence": 0.5}
        )
        result = parse_adjustment_plan(data)
        self.assertIsNone(result)

    def test_parse_adjustment_plan_adjustments_dict(self):
        data = json.dumps(
            {"adjustments": {"key": "value"}, "next_step": "verify", "confidence": 0.5}
        )
        result = parse_adjustment_plan(data)
        self.assertIsNone(result)

    def test_parse_adjustment_plan_adjustment_missing_fields(self):
        data = json.dumps(
            {
                "adjustments": [{"menu": "White Balance"}],
                "next_step": "verify",
                "confidence": 0.5,
            }
        )
        result = parse_adjustment_plan(data)
        self.assertIsNone(result)

    def test_parse_adjustment_plan_valid_json_string(self):
        invalid = '{"adjustments": [], "next_step": "verify", "confidence": 0.5}'
        result = parse_adjustment_plan(invalid)
        self.assertIsNotNone(result)

    def test_parse_adjustment_plan_confidence_out_of_range(self):
        data = json.dumps({"adjustments": [], "next_step": "verify", "confidence": 1.5})
        result = parse_adjustment_plan(data)
        self.assertIsNotNone(result)
        self.assertEqual(result.confidence, 1.5)


if __name__ == "__main__":
    unittest.main()
