"""Tests for build_history_block peak-luminance trend (#729).

History entries are newest-first (as returned by load_history); the trend
line must only compare peaks within the newest session's mode.
"""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

import server as server_module
from calcore.llm import build_history_block, predict_initial_settings
from calcore.models import AnalysisConfig, LLMConfig
from server import app as server_app


def _entry(mode: str, peak: float, date: str = "2026-01-01T00:00:00+00:00") -> dict:
    return {"date": date, "mode": mode, "peak_luminance": peak}


_MIXED_MODE_ROUNDS = [
    ("SDR", 120), ("Dolby Vision", 700), ("HDR10", 1000),
    ("SDR", 121), ("Dolby Vision", 701), ("HDR10", 900),
    ("SDR", 122), ("Dolby Vision", 702), ("HDR10", 800),
]


def _write_history(root, entries):
    sessions_dir = Path(root) / "u8g"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    (sessions_dir / "sessions.jsonl").write_text(
        "\n".join(json.dumps(entry) for entry in entries) + "\n", encoding="utf-8"
    )


def _mixed_mode_entries():
    return [
        {
            "session_id": f"s{i}",
            "date": f"2026-01-{i + 1:02d}T00:00:00+00:00",
            "mode": mode,
            "peak_luminance": peak,
            "wb_final": {"two_point": {"R_gain": -2}},
        }
        for i, (mode, peak) in enumerate(_MIXED_MODE_ROUNDS)
    ]


class HistoryBlockTrendTests(unittest.TestCase):
    def test_aging_panel_warns(self):
        # Oldest->newest: 1000, 900, 800 nits -> declining ~100 nit/session.
        history = [_entry("HDR10", 800), _entry("HDR10", 900), _entry("HDR10", 1000)]
        block = build_history_block(history)
        self.assertIn("TREND: Peak luminance declining ~100.0 nit/session", block)

    def test_brighter_panel_no_warning(self):
        # Oldest->newest: 800, 900, 1000 nits -> brighter; no aging warning.
        history = [_entry("HDR10", 1000), _entry("HDR10", 900), _entry("HDR10", 800)]
        block = build_history_block(history)
        self.assertNotIn("TREND", block)

    def test_sdr_hdr_mixing_no_warning(self):
        # Newest HDR session after an old SDR one: only one HDR peak, skip trend.
        history = [_entry("HDR10", 1000), _entry("SDR", 120)]
        block = build_history_block(history)
        self.assertNotIn("TREND", block)
        self.assertIn("[HDR10]", block)
        self.assertIn("[SDR]", block)

    def test_mixed_modes_aging_beyond_top_three_warns(self):
        # Alternating HDR10 / Dolby Vision / SDR across 3 rounds (newest-first).
        # Older HDR10 sessions sit beyond the first 3 entries that get printed,
        # but must still contribute to the HDR10 trend.
        history = [
            _entry("HDR10", 800, "2026-03-03T00:00:00+00:00"),
            _entry("Dolby Vision", 750, "2026-03-02T00:00:00+00:00"),
            _entry("SDR", 120, "2026-03-01T00:00:00+00:00"),
            _entry("HDR10", 900, "2026-02-03T00:00:00+00:00"),
            _entry("Dolby Vision", 800, "2026-02-02T00:00:00+00:00"),
            _entry("SDR", 120, "2026-02-01T00:00:00+00:00"),
            _entry("HDR10", 1000, "2026-01-03T00:00:00+00:00"),
            _entry("Dolby Vision", 850, "2026-01-02T00:00:00+00:00"),
            _entry("SDR", 120, "2026-01-01T00:00:00+00:00"),
        ]
        block = build_history_block(history)
        self.assertIn("TREND: Peak luminance declining ~100.0 nit/session", block)
        # Only the 3 newest entries are listed verbatim.
        self.assertIn("2026-03-03", block)
        self.assertIn("2026-03-01", block)
        self.assertNotIn("2026-02-03", block)


class MixedModeTrendThroughEndpointTests(unittest.TestCase):
    """The prompt path must see same-mode history beyond the 3 listed sessions.

    server.py loads history with a limit before build_history_block's mode
    filter runs; with limit=3 an alternating-mode rotation hides the aging
    trend even though older same-mode sessions exist on disk (#729 review).
    """

    def setUp(self):
        self.client = TestClient(server_app)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def test_trend_visible_when_same_mode_sessions_beyond_third(self):
        # Three rounds of SDR / Dolby Vision / HDR10 with HDR peaks falling
        # 1000 -> 900 -> 800. The two older HDR10 sessions sit beyond the
        # third newest entry, so only a wider load window can see the trend.
        _write_history(self._tmp.name, _mixed_mode_entries())

        sid = self.client.post("/api/session", json={"tv_key": "u8g"}).json()["id"]
        self.client.post(f"/api/session/{sid}/mode", json={"mode": "HDR10"})
        self.client.post(
            f"/api/session/{sid}/llm/configure",
            json={"endpoint": "http://localhost:4000", "model": "test-model"},
        )

        canned = json.dumps({
            "choices": [{
                "message": {"content": json.dumps({"settings": [], "confidence": 0.5})}
            }]
        }).encode("utf-8")
        mock_response = MagicMock()
        mock_response.read = lambda: canned

        with patch.dict(os.environ, {"TVCAL_HISTORY_DIR": self._tmp.name}), \
             patch("urllib.request.urlopen") as mock_urlopen:
            mock_urlopen.return_value.__enter__.return_value = mock_response
            resp = self.client.get(f"/api/session/{sid}/predicted-settings")

        self.assertEqual(resp.status_code, 200)
        mock_urlopen.assert_called_once()
        sent_body = json.loads(mock_urlopen.call_args[0][0].data)
        prompt = " ".join(m["content"] for m in sent_body["messages"])
        self.assertIn("TREND: Peak luminance declining ~100.0 nit/session", prompt)

    def test_background_llm_history_limit_preserves_trend(self):
        _write_history(self._tmp.name, _mixed_mode_entries())

        with patch.dict(os.environ, {"TVCAL_HISTORY_DIR": self._tmp.name}), \
             patch.object(server_module, "_calcore_analyze") as mock_analyze, \
             patch.object(server_module, "_call_llm", return_value="") as mock_call:
            mock_analyze.return_value = MagicMock()
            server_module._run_llm_background(
                "background-sid",
                [],
                AnalysisConfig(mode="hdr"),
                "baseline",
                LLMConfig(endpoint="http://localhost:4000", model="test-model"),
                tv_key="u8g",
            )

        mock_call.assert_called_once()
        history_block = mock_call.call_args.kwargs["history_block"]
        self.assertIn("TREND: Peak luminance declining ~100.0", history_block)

    def test_warm_start_includes_same_mode_settings_beyond_history_limit(self):
        modes = [
            "HDR10", "SDR", "Dolby Vision", "SDR", "Dolby Vision", "HDR10",
            "SDR", "Dolby Vision", "SDR", "Dolby Vision", "SDR", "HDR10",
        ]
        gains = {0: -90, 5: -50, 11: -10}
        entries = []
        for i, mode in enumerate(modes):
            entry = {
                "session_id": f"s{i}",
                "date": f"2026-02-{i + 1:02d}T00:00:00+00:00",
                "mode": mode,
                "peak_luminance": 800 if mode == "HDR10" else 120,
            }
            if i in gains:
                entry["wb_final"] = {"two_point": {"R_gain": gains[i]}}
            entries.append(entry)
        _write_history(self._tmp.name, entries)

        sid = self.client.post("/api/session", json={"tv_key": "u8g"}).json()["id"]
        self.client.post(f"/api/session/{sid}/mode", json={"mode": "HDR10"})
        self.client.post(
            f"/api/session/{sid}/llm/configure",
            json={"endpoint": "http://localhost:4000", "model": "test-model"},
        )
        canned = json.dumps({
            "choices": [{
                "message": {"content": json.dumps({"settings": [], "confidence": 0.5})}
            }]
        }).encode("utf-8")
        mock_response = MagicMock()
        mock_response.read = lambda: canned

        with patch.dict(os.environ, {"TVCAL_HISTORY_DIR": self._tmp.name}), \
             patch("urllib.request.urlopen") as mock_urlopen:
            mock_urlopen.return_value.__enter__.return_value = mock_response
            resp = self.client.get(f"/api/session/{sid}/predicted-settings")

        self.assertEqual(resp.status_code, 200)
        mock_urlopen.assert_called_once()
        sent_body = json.loads(mock_urlopen.call_args[0][0].data)
        prompt = " ".join(m["content"] for m in sent_body["messages"])
        self.assertIn('"R_gain": -90', prompt)
        self.assertIn('"R_gain": -50', prompt)
        self.assertIn('"R_gain": -10', prompt)


class WarmStartSettingsTests(unittest.TestCase):
    def test_entries_without_settings_do_not_crowd_out_saved_settings(self):
        history = [
            {"date": "2026-03-07", "mode": "HDR10", "peak_luminance": 800},
            {"date": "2026-03-06", "mode": "HDR10", "peak_luminance": 850},
            {"date": "2026-03-05", "mode": "HDR10", "peak_luminance": 900},
            {"date": "2026-03-04", "mode": "HDR10",
             "wb_final": {"two_point": {"R_gain": -30}}},
            {"date": "2026-03-03", "mode": "HDR10",
             "wb_final": {"two_point": {"R_gain": -20}}},
            {"date": "2026-03-02", "mode": "HDR10",
             "wb_final": {"two_point": {"R_gain": -10}}},
            {"date": "2026-03-01", "mode": "HDR10",
             "wb_final": {"two_point": {"R_gain": -99}}},
        ]
        block = build_history_block(history, include_settings=True)
        self.assertIn('"R_gain": -30', block)
        self.assertIn('"R_gain": -20', block)
        self.assertIn('"R_gain": -10', block)
        self.assertNotIn('"R_gain": -99', block)

        llm = LLMConfig(endpoint="http://localhost:4000", model="test-model")
        canned = json.dumps({
            "choices": [{
                "message": {"content": json.dumps({"settings": [], "confidence": 0.5})}
            }]
        }).encode("utf-8")
        mock_response = MagicMock()
        mock_response.read = lambda: canned
        with patch("urllib.request.urlopen") as mock_urlopen:
            mock_urlopen.return_value.__enter__.return_value = mock_response
            result = predict_initial_settings(
                phase="white_balance",
                history=history,
                baseline=None,
                tv_schema=None,
                llm=llm,
                mode="HDR10",
            )
        mock_urlopen.assert_called_once()
        sent_body = json.loads(mock_urlopen.call_args[0][0].data)
        prompt = sent_body["messages"][1]["content"]
        self.assertIn('"R_gain": -30', prompt)
        self.assertIn('"R_gain": -20', prompt)
        self.assertIn('"R_gain": -10', prompt)
        self.assertNotIn('"R_gain": -99', prompt)
        self.assertEqual(result.source, "history")


if __name__ == "__main__":
    unittest.main()