"""Tests for build_history_block peak-luminance trend (#729).

History entries are newest-first (as returned by load_history); the trend
line must only compare peaks within the newest session's mode.
"""

import unittest

from calcore.llm import build_history_block


def _entry(mode: str, peak: float, date: str = "2026-01-01T00:00:00+00:00") -> dict:
    return {"date": date, "mode": mode, "peak_luminance": peak}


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


if __name__ == "__main__":
    unittest.main()