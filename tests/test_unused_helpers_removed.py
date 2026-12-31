"""Unused backend helpers stay removed and old state files still load (#888)."""

import inspect
import json

import calcore.llm as llm
import calibrator
import calibrator.file_watcher as fw
import calibrator.reports as reports
import calibrator.utils as utils
from calcore import AnalysisConfig, SessionState
from cli import load_state


def test_unused_helpers_are_removed():
    assert not hasattr(utils, "rating_emoji")
    assert not hasattr(utils, "direction_hint")
    assert not hasattr(utils, "get_all_measurements")
    assert not hasattr(reports, "comparison_payload")
    assert not hasattr(llm, "hash_summary")
    assert "last_report_hash" not in SessionState.__dataclass_fields__
    assert "rating_emoji" not in calibrator.__all__
    assert "direction_hint" not in calibrator.__all__


def test_watcher_drops_unused_grayscale_level_count():
    assert "grayscale_level_count" not in inspect.signature(fw.start_watching).parameters
    assert "grayscale_level_count" not in inspect.signature(fw._ZROHandler).parameters


def test_legacy_state_with_last_report_hash_still_loads(tmp_path):
    path = tmp_path / "tv_calibration_state.json"
    path.write_text(
        json.dumps(
            {
                "phase": "wb",
                "last_mtime": 42.0,
                "last_report_hash": "legacy-hash",
                "config": {
                    "mode": "hdr",
                    "eotf": "pq",
                    "target_space": "p3d65",
                    "code_max": 1023,
                },
            }
        ),
        encoding="utf-8",
    )
    loaded = load_state(path, AnalysisConfig())
    assert loaded.phase == "wb"
    assert loaded.last_mtime == 42.0
    assert not hasattr(loaded, "last_report_hash")
