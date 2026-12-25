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
            "01/01/2024 16:00:10\t16\t16\t235\t30.00\t0.1500\t0.0600\t50"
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

if __name__ == "__main__":
    unittest.main()
