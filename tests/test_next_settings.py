"""End-to-end tests for POST /api/session/{sid}/next-settings (#337)."""

import json
import unittest
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

import server as server_module
from server import app as server_app
from calcore.eotf import pq_target_nits
from calcore.colour import xyY_to_xyz
from calcore.llm import NextSettingsPrediction
from calcore.models import Measurement


class TestNextSettingsAPI(unittest.TestCase):
    """Integration tests for the convergence-aware next-settings endpoint."""

    def setUp(self):
        self.client = TestClient(server_app)

    def _create_session(self):
        resp = self.client.post("/api/session", json={"tv_key": "u8g"})
        self.assertEqual(resp.status_code, 200)
        return resp.json()["id"]

    def _to_post_grayscale(self, sid):
        """Navigate the session to post_grayscale with near-perfect D65 patches."""
        self.client.post(f"/api/session/{sid}/mode", json={"mode": "SDR"})
        self.client.post(f"/api/session/{sid}/prepared")

        header = "Date and time\tR\tG\tB\tY\tx\ty\tmsec"
        rows = [header]
        for pct in range(0, 101, 10):
            # Full-range codes: sessions default to signal_range="full" (#735).
            v = int(pct / 100 * 255)
            Y = pct / 100 * 120.0 if pct > 0 else 0.01
            ts = f"01/01/2024 12:00:{pct:02d}"
            rows.append(f"{ts}\t{v}\t{v}\t{v}\t{Y:.2f}\t0.3127\t0.3290\t50")
        csv_str = "\n".join(rows)

        self.client.post(
            f"/api/session/{sid}/import/zro",
            files={"file": ("pre.csv", csv_str.encode(), "text/csv")},
        )
        self.client.post(f"/api/session/{sid}/next")  # luminance
        white_csv = (
            "Date and time\tR\tG\tB\tY\tx\ty\tmsec\n"
            "01/01/2024 13:00:00\t235\t235\t235\t120.00\t0.3127\t0.3290\t50"
        )
        self.client.post(
            f"/api/session/{sid}/import/zro",
            files={"file": ("lum.csv", white_csv.encode(), "text/csv")},
        )
        self.client.post(f"/api/session/{sid}/next")  # white_balance
        wb_csv = (
            "Date and time\tR\tG\tB\tY\tx\ty\tmsec\n"
            "01/01/2024 14:00:00\t188\t188\t188\t96.00\t0.3127\t0.3290\t50\n"
            "01/01/2024 14:00:05\t71\t71\t71\t36.00\t0.3127\t0.3290\t50"
        )
        self.client.post(
            f"/api/session/{sid}/import/zro",
            files={"file": ("wb.csv", wb_csv.encode(), "text/csv")},
        )
        self.client.post(f"/api/session/{sid}/next")  # gamma
        gamma_csv = (
            "Date and time\tR\tG\tB\tY\tx\ty\tmsec\n"
            "01/01/2024 15:00:00\t47\t47\t47\t8.50\t0.3127\t0.3290\t50\n"
            "01/01/2024 15:00:05\t94\t94\t94\t29.00\t0.3127\t0.3290\t50\n"
            "01/01/2024 15:00:10\t141\t141\t141\t62.00\t0.3127\t0.3290\t50\n"
            "01/01/2024 15:00:15\t188\t188\t188\t104.00\t0.3127\t0.3290\t50"
        )
        self.client.post(
            f"/api/session/{sid}/import/zro",
            files={"file": ("gamma.csv", gamma_csv.encode(), "text/csv")},
        )
        self.client.post(f"/api/session/{sid}/next")  # color_tuner
        cms_csv = (
            "Date and time\tR\tG\tB\tY\tx\ty\tmsec\n"
            "01/01/2024 16:00:00\t235\t16\t16\t30.00\t0.6400\t0.3300\t50\n"
            "01/01/2024 16:00:05\t16\t235\t16\t30.00\t0.3000\t0.6000\t50\n"
            "01/01/2024 16:00:10\t16\t16\t235\t30.00\t0.1500\t0.0600\t50\n"
            "01/01/2024 16:00:15\t16\t235\t235\t94.50\t0.2250\t0.3290\t50\n"
            "01/01/2024 16:00:20\t235\t16\t235\t34.20\t0.3210\t0.1540\t50\n"
            "01/01/2024 16:00:25\t235\t235\t16\t111.30\t0.4190\t0.5050\t50"
        )
        self.client.post(
            f"/api/session/{sid}/import/zro",
            files={"file": ("cms.csv", cms_csv.encode(), "text/csv")},
        )
        self.client.post(f"/api/session/{sid}/next")  # post_grayscale
        self.client.post(
            f"/api/session/{sid}/import/zro",
            files={"file": ("post.csv", csv_str.encode(), "text/csv")},
        )

    def _configure_llm(self, sid):
        self.client.post(
            f"/api/session/{sid}/llm/configure",
            json={"endpoint": "http://localhost:4000", "model": "test-model"},
        )

    def test_returns_404_for_unknown_session(self):
        resp = self.client.post("/api/session/nonexistent/next-settings")
        self.assertEqual(resp.status_code, 404)

    def test_returns_400_when_no_measurements(self):
        sid = self._create_session()
        resp = self.client.post(f"/api/session/{sid}/next-settings")
        self.assertEqual(resp.status_code, 400)

    def test_returns_null_when_llm_not_configured(self):
        sid = self._create_session()
        self._to_post_grayscale(sid)
        resp = self.client.post(f"/api/session/{sid}/next-settings")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIsNone(data["next_settings"])
        self.assertEqual(data["reason"], "LLM not configured")

    def test_converged_records_no_round(self):
        """A converged prediction (no deltas) records no round on the session."""
        sid = self._create_session()
        self._to_post_grayscale(sid)
        self._configure_llm(sid)

        converged = NextSettingsPrediction(
            adjustments=[],
            next_step="verify",
            confidence=0.95,
            converged=True,
            stalled=False,
            rounds_used=0,
            rounds_remaining=3,
            convergence={"avg_de": 1.2, "max_de": 2.5, "gamma_deviation": None},
            message="within tolerance",
            source="converged",
        )

        with patch("server._predict_next_settings", return_value=converged):
            resp = self.client.post(f"/api/session/{sid}/next-settings")

        self.assertEqual(resp.status_code, 200)
        pred = resp.json()["next_settings"]
        self.assertTrue(pred["converged"])
        self.assertEqual(pred["next_step"], "verify")
        self.assertEqual(pred["source"], "converged")
        # Converged path produces no deltas, so no round is recorded.
        self.assertEqual(
            server_module.store.sessions[sid].get("llm_adjustment_rounds", []), []
        )

    def test_llm_path_records_round(self):
        """An out-of-tolerance prediction with deltas records one round."""
        sid = self._create_session()
        self._to_post_grayscale(sid)
        self._configure_llm(sid)

        fake = NextSettingsPrediction(
            adjustments=[
                {
                    "menu": "White Balance",
                    "setting": "R Gain",
                    "to": -3,
                    "scope": "global",
                }
            ],
            next_step="rerun_grayscale",
            confidence=0.8,
            converged=False,
            stalled=False,
            rounds_used=0,
            rounds_remaining=3,
            convergence={"avg_de": 3.5, "max_de": 5.0, "gamma_deviation": None},
            message="out of tolerance",
            source="llm",
        )

        with patch("server._predict_next_settings", return_value=fake):
            resp = self.client.post(f"/api/session/{sid}/next-settings")

        self.assertEqual(resp.status_code, 200)
        pred = resp.json()["next_settings"]
        self.assertEqual(pred["source"], "llm")
        self.assertEqual(pred["next_step"], "rerun_grayscale")

        rounds = server_module.store.sessions[sid]["llm_adjustment_rounds"]
        self.assertEqual(len(rounds), 1)
        self.assertEqual(rounds[0]["round"], 1)
        self.assertEqual(rounds[0]["residual"]["avg_de"], 3.5)
        self.assertEqual(len(rounds[0]["suggested"]), 1)

    def test_null_prediction_records_no_round(self):
        """When the predictor returns None, the endpoint surfaces a reason."""
        sid = self._create_session()
        self._to_post_grayscale(sid)
        self._configure_llm(sid)

        with patch("server._predict_next_settings", return_value=None):
            resp = self.client.post(f"/api/session/{sid}/next-settings")

        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIsNone(data["next_settings"])
        self.assertEqual(data["reason"], "LLM returned no result")
        self.assertEqual(
            server_module.store.sessions[sid].get("llm_adjustment_rounds", []), []
        )


class TestNextSettingsPerPhaseRounds(unittest.TestCase):
    """Adjustment rounds must not leak across phases (#731).

    Three white_balance rounds are recorded, then the first gamma call: the
    gamma phase starts with an empty budget (source ``llm``, rounds_used 0)
    instead of inheriting the WB rounds and hitting the ceiling.
    """

    def setUp(self):
        self.client = TestClient(server_app)

    def _session_at_gamma(self, seed_rounds):
        """HDR10 session parked at gamma with off-target PQ measurements."""
        resp = self.client.post("/api/session", json={"tv_key": "u8g"})
        self.assertEqual(resp.status_code, 200)
        sid = resp.json()["id"]
        self.client.post(f"/api/session/{sid}/mode", json={"mode": "HDR10"})
        self.client.post(f"/api/session/{sid}/prepared")
        self.client.post(
            f"/api/session/{sid}/llm/configure",
            json={"endpoint": "http://localhost:4000", "model": "test-model"},
        )
        session = server_module.store.get(sid)
        session["step"] = "gamma"
        wx, wy = 0.3127, 0.3290
        for pct in range(0, 101, 10):
            n = pct / 100.0
            code = round(n * 1023)
            meas_y = pq_target_nits(n, 1000.0) * 1.10  # 10% over: not converged
            X, Y, Z = xyY_to_xyz(wx, wy, meas_y)
            session.setdefault("gamma_measurements", []).append(
                Measurement(
                    x=wx, y=wy, Y=Y, X=X, Z=Z,
                    label=f"{pct}% Gray",
                    stimulus_rgb=(code, code, code),
                )
            )
        session["llm_adjustment_rounds"] = [
            {
                "round": i + 1,
                "phase": phase,
                "residual": {"avg_de": avg},
                "suggested": [],
                "timestamp": "2025-01-01T00:00:00+00:00",
            }
            for i, (phase, avg) in enumerate(seed_rounds)
        ]
        return sid

    @staticmethod
    def _plan():
        return {
            "adjustments": [
                {
                    "menu": "Gamma",
                    "setting": "20% Stimulus",
                    "from": 0,
                    "to": -2,
                    "scope": "global",
                    "reason": "Damped gamma correction.",
                }
            ],
            "next_step": "rerun_grayscale",
            "confidence": 0.8,
        }

    def _patch_urlopen(self, payload):
        mock_response = {"choices": [{"message": {"content": json.dumps(payload)}}]}
        p = patch("urllib.request.urlopen")
        mock_urlopen = p.start()
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps(mock_response).encode()
        mock_urlopen.return_value.__enter__ = lambda s: mock_resp
        mock_urlopen.return_value.__exit__ = lambda s, *a: None
        return p, mock_urlopen

    def test_first_gamma_call_ignores_wb_rounds(self):
        sid = self._session_at_gamma(
            [("white_balance", 12.69)] * 3
        )
        p, mock_urlopen = self._patch_urlopen(self._plan())
        try:
            resp = self.client.post(f"/api/session/{sid}/next-settings")
            mock_urlopen.assert_called_once()
        finally:
            p.stop()
        self.assertEqual(resp.status_code, 200)
        pred = resp.json()["next_settings"]
        self.assertEqual(pred["source"], "llm")
        self.assertEqual(pred["rounds_used"], 0)

    def test_still_stalls_on_two_equal_rounds_same_phase(self):
        # Two gamma-phase rounds whose last residual is within the stall
        # epsilon of the live reading must still trip stall detection
        # (ceiling, no network).
        sid = self._session_at_gamma([])
        session = server_module.store.get(sid)
        cfg = server_module._session_to_analysis_config(session)
        patches = [
            server_module._measurement_to_patch(m)
            for m in server_module._get_phase_measurements(session)
        ]
        target = session.get("target")
        summary = server_module._calcore_analyze(
            patches, cfg, target.white_point_xy if target else None
        )
        avg = summary.grayscale_avg_de
        self.assertIsNotNone(avg)
        session["llm_adjustment_rounds"] = [
            {
                "round": 1,
                "phase": "gamma",
                "residual": {"avg_de": avg + 0.4},
                "suggested": [],
                "timestamp": "2025-01-01T00:00:00+00:00",
            },
            {
                "round": 2,
                "phase": "gamma",
                "residual": {"avg_de": avg + 0.1},  # improvement 0.1 < eps 0.3
                "suggested": [],
                "timestamp": "2025-01-01T00:00:01+00:00",
            },
        ]
        p, mock_urlopen = self._patch_urlopen(self._plan())
        try:
            resp = self.client.post(f"/api/session/{sid}/next-settings")
            mock_urlopen.assert_not_called()
        finally:
            p.stop()
        self.assertEqual(resp.status_code, 200)
        pred = resp.json()["next_settings"]
        self.assertEqual(pred["source"], "ceiling")
        self.assertTrue(pred["stalled"])


class TestNextSettingsHDR10Gamma(unittest.TestCase):
    """HDR10/PQ gamma-phase convergence via the real endpoint (#656)."""

    def setUp(self):
        self.client = TestClient(server_app)

    def _hdr10_session_at_gamma(self):
        """Create an HDR10 session parked at the gamma step, ready for measurements."""
        resp = self.client.post("/api/session", json={"tv_key": "u8g"})
        self.assertEqual(resp.status_code, 200)
        sid = resp.json()["id"]
        self.client.post(f"/api/session/{sid}/mode", json={"mode": "HDR10"})
        self.client.post(f"/api/session/{sid}/prepared")
        self.client.post(
            f"/api/session/{sid}/llm/configure",
            json={"endpoint": "http://localhost:4000", "model": "test-model"},
        )
        session = server_module.store.get(sid)
        self.assertEqual(session.get("code_scale"), "10bit")
        session["step"] = "gamma"
        return sid

    def _pq_measurements(self, pq_error_pct=0.0):
        """Grayscale sweep tracking ST.2084 within ``pq_error_pct`` at every step."""
        wx, wy = 0.3127, 0.3290
        measurements = []
        for pct in range(0, 101, 10):
            n = pct / 100.0
            code = round(n * 1023)
            target_y = pq_target_nits(n, 1000.0)
            meas_y = target_y * (1.0 + pq_error_pct / 100.0)
            X, Y, Z = xyY_to_xyz(wx, wy, meas_y)
            measurements.append(
                Measurement(
                    x=wx,
                    y=wy,
                    Y=Y,
                    X=X,
                    Z=Z,
                    label=f"{pct}% Gray",
                    stimulus_rgb=(code, code, code),
                )
            )
        return measurements

    def test_next_settings_hdr_gamma_short_circuits_to_verify(self):
        sid = self._hdr10_session_at_gamma()
        session = server_module.store.get(sid)
        session["gamma_measurements"] = self._pq_measurements(pq_error_pct=0.0)

        resp = self.client.post(f"/api/session/{sid}/next-settings")
        self.assertEqual(resp.status_code, 200)
        pred = resp.json()["next_settings"]
        self.assertEqual(pred["next_step"], "verify")
        self.assertEqual(pred["source"], "converged")
        self.assertTrue(pred["converged"])
        self.assertEqual(
            server_module.store.sessions[sid].get("llm_adjustment_rounds", []), []
        )


class TestNextSettingsCompletenessGating(unittest.TestCase):
    """Step completeness gating for /next-settings and partial re-measure (#823)."""

    HEADER = "Date and time\tR\tG\tB\tY\tx\ty\tmsec"
    LEVELS = [round(pct * 255 / 100) for pct in range(0, 101, 10)]

    def setUp(self):
        self.client = TestClient(server_app)

    def _csv(self, hour, rows):
        lines = [self.HEADER]
        for i, (r, g, b, nits, x, y) in enumerate(rows):
            lines.append(
                f"01/01/2024 {hour:02d}:00:{i * 3:02d}\t{r}\t{g}\t{b}\t{nits:.4f}\t{x}\t{y}\t50"
            )
        return "\n".join(lines).encode()

    def _perfect_ramp(self):
        return [
            (v, v, v, 120.0 * (v / 255) ** 2.2, 0.3127, 0.3290)
            for v in self.LEVELS
        ]

    def _import(self, sid, hour, rows):
        resp = self.client.post(
            f"/api/session/{sid}/import/zro",
            files={"file": ("m.csv", self._csv(hour, rows), "text/csv")},
        )
        self.assertEqual(resp.status_code, 200, resp.text)

    def _configure_llm(self, sid):
        self.client.post(
            f"/api/session/{sid}/llm/configure",
            json={"endpoint": "http://localhost:4000", "model": "test-model"},
        )

    def _to_step(self, target_step):
        sid = self.client.post("/api/session", json={"tv_key": "u8g"}).json()["id"]
        self.client.post(f"/api/session/{sid}/mode", json={"mode": "SDR"})
        self.client.post(f"/api/session/{sid}/prepared")
        ramp = self._perfect_ramp()
        stages = [
            ("pre_grayscale", ramp),
            ("luminance", [(255, 255, 255, 120.0, 0.3127, 0.3290)]),
            (
                "white_balance",
                [
                    (204, 204, 204, 120.0 * (204 / 255) ** 2.2, 0.3127, 0.3290),
                    (77, 77, 77, 120.0 * (77 / 255) ** 2.2, 0.3127, 0.3290),
                ],
            ),
            (
                "gamma",
                [
                    (v, v, v, 120.0 * (v / 255) ** 2.2, 0.3127, 0.3290)
                    for v in (51, 102, 153, 204)
                ],
            ),
            (
                "color_tuner",
                [
                    (255, 0, 0, 25.5, 0.64, 0.33),
                    (0, 255, 0, 85.8, 0.30, 0.60),
                    (0, 0, 255, 8.7, 0.15, 0.06),
                    (0, 255, 255, 94.5, 0.225, 0.329),
                    (255, 0, 255, 34.2, 0.321, 0.154),
                    (255, 255, 0, 111.3, 0.419, 0.505),
                ],
            ),
        ]
        for hour, (name, rows) in enumerate(stages, start=12):
            if name == target_step:
                break
            self._import(sid, hour, rows)
            nxt = self.client.post(f"/api/session/{sid}/next")
            self.assertEqual(nxt.status_code, 200, nxt.text)
        self.assertEqual(server_module.store.sessions[sid]["step"], target_step)
        return sid

    def test_single_patch_post_ramp_is_not_converged_and_next_stays_400(self):
        sid = self._to_step("post_grayscale")
        self._import(sid, 20, [self._perfect_ramp()[5]])
        self._configure_llm(sid)

        with patch("urllib.request.urlopen") as mock_urlopen:
            resp = self.client.post(f"/api/session/{sid}/next-settings")
            mock_urlopen.assert_not_called()

        self.assertEqual(resp.status_code, 200)
        pred = resp.json()["next_settings"]
        self.assertFalse(pred["converged"])
        self.assertEqual(pred["source"], "incomplete")
        self.assertFalse(pred["convergence"]["complete"])
        self.assertEqual(
            server_module.store.sessions[sid].get("llm_adjustment_rounds", []), []
        )
        self.assertEqual(self.client.post(f"/api/session/{sid}/next").status_code, 400)

    def test_paused_six_of_eleven_ramp_is_not_converged_and_next_stays_400(self):
        sid = self._to_step("post_grayscale")
        self._import(sid, 20, self._perfect_ramp()[:6])
        self._configure_llm(sid)

        with patch("urllib.request.urlopen") as mock_urlopen:
            resp = self.client.post(f"/api/session/{sid}/next-settings")
            mock_urlopen.assert_not_called()

        self.assertEqual(resp.status_code, 200)
        pred = resp.json()["next_settings"]
        self.assertFalse(pred["converged"])
        self.assertEqual(pred["source"], "incomplete")
        self.assertEqual(self.client.post(f"/api/session/{sid}/next").status_code, 400)

    def test_single_gain_wb_is_not_converged_and_next_stays_400(self):
        sid = self._to_step("white_balance")
        gain_only = [(204, 204, 204, 120.0 * (204 / 255) ** 2.2, 0.3127, 0.3290)]
        self._import(sid, 20, gain_only)
        self._configure_llm(sid)

        with patch("urllib.request.urlopen") as mock_urlopen:
            resp = self.client.post(f"/api/session/{sid}/next-settings")
            mock_urlopen.assert_not_called()

        self.assertEqual(resp.status_code, 200)
        pred = resp.json()["next_settings"]
        self.assertFalse(pred["converged"])
        self.assertEqual(pred["source"], "incomplete")
        self.assertEqual(pred["next_step"], "rerun_wb")
        self.assertEqual(self.client.post(f"/api/session/{sid}/next").status_code, 400)

    def test_partial_remeasure_after_full_ramp_keeps_report_levels_and_converges(self):
        sid = self._to_step("post_grayscale")
        ramp = self._perfect_ramp()
        bad_mid = (ramp[5][0], ramp[5][1], ramp[5][2], ramp[5][3], 0.2900, 0.3100)
        self._import(sid, 20, [*ramp[:5], bad_mid, *ramp[6:]])
        self.assertEqual(self.client.post(f"/api/session/{sid}/next").status_code, 200)
        repass = self.client.post(
            f"/api/session/{sid}/repass",
            json={"action": "repatch", "patches": ["50% Gray"], "reason": "fix 50%"},
        )
        self.assertEqual(repass.status_code, 200)

        # Single-patch re-measure >45s later preserves the prior 10 ramp levels.
        self._import(sid, 21, [ramp[5]])
        self._configure_llm(sid)

        report = self.client.get(f"/api/session/{sid}/report").json()
        self.assertEqual(len(report["post_cal"]["measurements"]), len(self.LEVELS))

        with patch("urllib.request.urlopen") as mock_urlopen:
            resp = self.client.post(f"/api/session/{sid}/next-settings")
            mock_urlopen.assert_not_called()

        self.assertEqual(resp.status_code, 200)
        pred = resp.json()["next_settings"]
        self.assertTrue(pred["converged"])
        self.assertEqual(pred["source"], "converged")
        self.assertEqual(self.client.post(f"/api/session/{sid}/next").status_code, 200)

    def test_descending_timestamp_full_ramp_completeness_matches_gate(self):
        """#828: a full ramp whose CSV rows carry descending timestamps must
        read complete from both /next-settings' completeness check and the
        /next gate — they used to disagree (1/11 vs 11/11) because the
        completeness check stopped its run at the first out-of-order pair."""
        from calibrator.session import (
            grayscale_levels_covered,
            grayscale_levels_for_ramp,
        )
        from calibrator.utils import get_phase_completeness

        sid = self._to_step("post_grayscale")
        rows = list(reversed(self._perfect_ramp()))
        lines = [self.HEADER]
        for i, (r, g, b, nits, x, y) in enumerate(rows):
            # Newest reading first: descending timestamps (#828).
            lines.append(
                f"01/01/2024 20:00:{30 - i * 3:02d}\t{r}\t{g}\t{b}\t{nits:.4f}\t{x}\t{y}\t50"
            )
        resp = self.client.post(
            f"/api/session/{sid}/import/zro",
            files={"file": ("desc.csv", "\n".join(lines).encode(), "text/csv")},
        )
        self.assertEqual(resp.status_code, 200, resp.text)

        session = server_module.store.sessions[sid]
        levels = grayscale_levels_for_ramp(session.get("grayscale_ramp_steps", 11))

        # Path 1: the /next-settings completeness check.
        complete, detail = get_phase_completeness(session)
        # Path 2: the /next gate's coverage count (same call next_step makes).
        done, missing = grayscale_levels_covered(
            session["post_measurements"],
            levels,
            session.get("signal_range", "auto"),
            session.get("code_scale", "8bit"),
            detect_sessions=True,
        )
        self.assertEqual(
            complete,
            done == len(levels),
            f"paths disagree: completeness={complete!r} ({detail!r}), "
            f"gate={done}/{len(levels)} (missing {missing})",
        )
        self.assertTrue(complete, detail)

    def test_descending_timestamp_full_ramp_next_settings_converges(self):
        """#828 endpoint regression: POST /next-settings must converge on a
        full ramp whose CSV rows carry descending timestamps. Fixing only the
        completeness counter left the endpoint scoring a 1-row "latest pass"
        (_latest_pass stopped at the first out-of-order pair), so it reported
        source=incomplete (1/11 patches) while /next already returned 200."""
        sid = self._to_step("post_grayscale")
        rows = list(reversed(self._perfect_ramp()))
        lines = [self.HEADER]
        for i, (r, g, b, nits, x, y) in enumerate(rows):
            # Newest reading first: descending timestamps (#828).
            lines.append(
                f"01/01/2024 20:00:{30 - i * 3:02d}\t{r}\t{g}\t{b}\t{nits:.4f}\t{x}\t{y}\t50"
            )
        resp = self.client.post(
            f"/api/session/{sid}/import/zro",
            files={"file": ("desc.csv", "\n".join(lines).encode(), "text/csv")},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self._configure_llm(sid)

        with patch("urllib.request.urlopen") as mock_urlopen:
            resp = self.client.post(f"/api/session/{sid}/next-settings")
            mock_urlopen.assert_not_called()

        self.assertEqual(resp.status_code, 200)
        pred = resp.json()["next_settings"]
        self.assertTrue(pred["converged"])
        self.assertEqual(pred["source"], "converged")
        self.assertEqual(self.client.post(f"/api/session/{sid}/next").status_code, 200)

    def test_two_gain_wb_readings_are_not_converged_and_next_stays_400(self):
        sid = self._to_step("white_balance")
        two_gains = [
            (191, 191, 191, 120.0 * (191 / 255) ** 2.2, 0.3127, 0.3290),
            (204, 204, 204, 120.0 * (204 / 255) ** 2.2, 0.3127, 0.3290),
        ]
        self._import(sid, 20, two_gains)
        self._configure_llm(sid)

        with patch("urllib.request.urlopen") as mock_urlopen:
            resp = self.client.post(f"/api/session/{sid}/next-settings")
            mock_urlopen.assert_not_called()

        self.assertEqual(resp.status_code, 200)
        pred = resp.json()["next_settings"]
        self.assertFalse(pred["converged"])
        self.assertEqual(pred["source"], "incomplete")
        self.assertEqual(self.client.post(f"/api/session/{sid}/next").status_code, 400)

    def test_assess_convergence_and_predict_respect_expected_patch_count(self):
        from calcore.llm import assess_convergence, predict_next_settings
        from calcore.models import AnalysisConfig, LLMConfig, Summary

        summary = Summary(
            grayscale_avg_de=0.1,
            grayscale_max_de=0.2,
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
            measured_patch_count=1,
            expected_patch_count=11,
        )
        assessment = assess_convergence(
            summary, "post_grayscale", rounds_used=3, round_cap=3, prev_avg_de=0.1
        )
        self.assertFalse(assessment.complete)
        self.assertFalse(assessment.converged)
        self.assertFalse(assessment.stalled)
        self.assertIn("1/11", assessment.detail)

        # Even at the round cap, an incomplete pass returns source="incomplete", not "ceiling".
        llm = LLMConfig(endpoint="http://localhost:4000", model="test-model")
        with patch("urllib.request.urlopen") as mock_urlopen:
            pred = predict_next_settings(
                summary,
                AnalysisConfig(),
                "post_grayscale",
                llm,
                prior_rounds=[{"round": i, "residual": {"avg_de": 0.1}, "suggested": []} for i in (1, 2, 3)],
                round_cap=3,
            )
            mock_urlopen.assert_not_called()
        self.assertIsNotNone(pred)
        self.assertEqual(pred.source, "incomplete")
        self.assertFalse(pred.converged)
        self.assertFalse(pred.stalled)


if __name__ == "__main__":
    unittest.main()
