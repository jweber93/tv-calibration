import json

from calcore import AnalysisConfig, LLMConfig, SessionState
from cli import load_state, save_state


def _state():
    return SessionState(
        phase="cms",
        last_mtime=123.0,
        config=AnalysisConfig(mode="sdr", eotf="gamma22", target_space="bt709", code_max=255),
        llm=LLMConfig(endpoint="http://localhost:4000", model="m", api_key="dummy-secret-key"),
    )


def test_save_state_does_not_persist_llm_or_api_key(tmp_path):
    path = tmp_path / "tv_calibration_state.json"
    save_state(path, _state())
    text = path.read_text(encoding="utf-8")
    assert "dummy-secret-key" not in text
    assert "llm" not in json.loads(text)
    assert "last_report_hash" not in json.loads(text)


def test_load_state_ignores_legacy_llm_section(tmp_path):
    path = tmp_path / "tv_calibration_state.json"
    path.write_text(
        json.dumps(
            {
                "phase": "wb",
                "last_mtime": 42.0,
                "last_report_hash": "h",
                "config": {"mode": "hdr", "eotf": "pq", "target_space": "p3d65", "code_max": 1023},
                "llm": {"endpoint": "http://x", "model": "m", "api_key": "old-secret"},
            }
        ),
        encoding="utf-8",
    )
    loaded = load_state(path, AnalysisConfig())
    assert loaded.phase == "wb"
    assert loaded.last_mtime == 42.0
    assert loaded.config.mode == "hdr"
    assert loaded.config.code_max == 1023
    assert loaded.llm.api_key == ""
    assert not hasattr(loaded, "last_report_hash")
