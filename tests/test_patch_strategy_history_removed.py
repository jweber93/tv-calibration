"""#882: patch strategy still runs on automatic runs, without empty step history."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import server
from calcore.models import CalMode, CalibrationTarget, Measurement, Summary


class _SyncThread:
    def __init__(self, target=None, args=(), kwargs=None, daemon=None):
        self._target = target
        self._args = args
        self._kwargs = kwargs or {}

    def start(self):
        self._target(*self._args, **self._kwargs)


def _session():
    return {
        "id": "test-sid",
        "step": "luminance",
        "llm_config": {"endpoint": "http://localhost:1234", "model": "test-model"},
        "target": CalibrationTarget(mode=CalMode.SDR, white_point_xy=(0.3127, 0.3290)),
        "lum_measurements": [
            Measurement(X=50.0, Y=131.0, Z=50.0, label="White 100%", stimulus_rgb=(235, 235, 235))
        ],
    }


def _summary():
    return Summary(
        grayscale_avg_de=1.94,
        grayscale_max_de=1.94,
        grayscale_over_3=0,
        gamma_midtones=None,
        pq_err_midtones=None,
        color_75_avg_de=None,
        color_75_max_de=None,
        color_75_chroma_avg=None,
        color_100_avg_de=None,
        color_100_max_de=None,
        color_100_chroma_avg=None,
        grayscale_rows=[],
        color_rows=[],
        meta={"measured_peak_y": 120.0},
        measured_patch_count=1,
        expected_patch_count=1,
    )


def test_automatic_run_broadcasts_strategy_and_prompt_has_no_history(monkeypatch):
    events = []
    monkeypatch.setattr(server._llm_events, "broadcast", lambda sid, payload: events.append(payload))
    strategy = {
        "focus": "confirm_only",
        "rationale": "r",
        "add_patches": [],
        "skip_patches": [],
        "confidence": 0.9,
    }
    llm_response = {"choices": [{"message": {"content": json.dumps(strategy)}}]}

    with patch.object(server, "threading") as mock_threading:
        mock_threading.Thread.side_effect = _SyncThread
        with patch.object(server, "_call_llm", return_value=""):
            with patch.object(server, "_calcore_analyze", return_value=_summary()):
                with patch("urllib.request.urlopen") as mock_urlopen:
                    mock_resp = MagicMock()
                    mock_resp.read.return_value = json.dumps(llm_response).encode()
                    mock_urlopen.return_value.__enter__ = lambda s: mock_resp
                    mock_urlopen.return_value.__exit__ = lambda s, *a: None
                    server._maybe_trigger_llm("test-sid", _session())

    assert any(e.get("event") == "patch_strategy" for e in events), events
    req = mock_urlopen.call_args[0][0]
    body = json.loads(req.data)
    prompt = body["messages"][1]["content"]
    payload = json.loads(prompt.split("PAYLOAD:\n", 1)[1])
    assert "session_step_history" not in payload
