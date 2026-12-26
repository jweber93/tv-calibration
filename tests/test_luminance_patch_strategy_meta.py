"""Regression test for #822 (review item 2).

At the SDR luminance step, analyze() normalises the summary meta to the
configured peak, so meta.measured_peak_y is the target (120.0), not the
reading. The patch-strategy call (the second auto-trigger LLM call fired by
_run_llm_background) must apply _phase_meta so its payload carries the
measured reading (131.0) and target_peak_y. Reverting ``mode=cfg.mode`` in
server.py's call to _query_next_patch_strategy would silently drop the
override — this test fails in that case.
"""

import json
import unittest
from unittest.mock import MagicMock, patch

import server
from calcore.models import CalMode, CalibrationTarget, Measurement, Summary


class _SyncThread:
    """Stand-in for threading.Thread that runs its target synchronously."""

    def __init__(self, target=None, args=(), kwargs=None, daemon=None):
        self._target = target
        self._args = args
        self._kwargs = kwargs or {}

    def start(self):
        self._target(*self._args, **self._kwargs)


def _white_measurement() -> Measurement:
    v = 235
    return Measurement(
        X=50.0, Y=131.0, Z=50.0,
        label="White 100%", stimulus_rgb=(v, v, v),
    )


def _session():
    return {
        "id": "test-sid",
        "step": "luminance",
        "llm_config": {"endpoint": "http://localhost:1234", "model": "test-model"},
        "target": CalibrationTarget(mode=CalMode.SDR, white_point_xy=(0.3127, 0.3290)),
        "lum_measurements": [_white_measurement()],
        "llm_step_history": [],
    }


def _luminance_summary() -> Summary:
    """What analyze() yields at the luminance step: meta normalised to target."""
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
        grayscale_rows=[
            {
                "label": "White 100%",
                "dE2000": 1.94,
                "gamma": None,
                "pq_error_pct": None,
                "target_xyz": [0.3127, 120.0, 0.3290],
                "measured_xyz": [0.3127, 131.0, 0.3290],
            }
        ],
        color_rows=[],
        meta={"measured_peak_y": 120.0},
        measured_patch_count=1,
        expected_patch_count=1,
    )


class TestLuminancePatchStrategyMeta(unittest.TestCase):
    def test_patch_strategy_prompt_carries_measured_reading(self):
        strategy_payload = {
            "focus": "confirm_only",
            "rationale": "r",
            "add_patches": [],
            "skip_patches": [],
            "confidence": 0.9,
        }
        llm_response = {
            "choices": [{"message": {"content": json.dumps(strategy_payload)}}]
        }

        with patch.object(server, "threading") as mock_threading:
            mock_threading.Thread.side_effect = _SyncThread
            with patch.object(server, "_call_llm", return_value=""):
                with patch.object(
                    server, "_calcore_analyze", return_value=_luminance_summary()
                ):
                    with patch("urllib.request.urlopen") as mock_urlopen:
                        mock_resp = MagicMock()
                        mock_resp.read.return_value = json.dumps(llm_response).encode()
                        mock_urlopen.return_value.__enter__ = lambda s: mock_resp
                        mock_urlopen.return_value.__exit__ = lambda s, *a: None
                        server._maybe_trigger_llm("test-sid", _session())

        # _call_llm is stubbed, so the only network call is the patch-strategy query.
        mock_urlopen.assert_called_once()
        req = mock_urlopen.call_args[0][0]
        body = json.loads(req.data)
        prompt = body["messages"][1]["content"]
        payload = json.loads(prompt.split("PAYLOAD:\n", 1)[1])
        meta = payload["current_summary"]["meta"]
        self.assertEqual(meta["measured_peak_y"], 131.0)  # reading, not normalized 120.0
        self.assertEqual(meta["target_peak_y"], 120.0)


if __name__ == "__main__":
    unittest.main()