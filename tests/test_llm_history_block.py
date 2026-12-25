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


if __name__ == "__main__":
    unittest.main()