"""Phase-aware measurement selection for the LLM/analysis paths (#726)."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

import server
from calcore.colour import xyY_to_xyz
from calcore.models import Measurement
from calibrator.utils import get_phase_measurements

D65 = (0.3127, 0.3290)
HEADER = "Date and time\tR\tG\tB\tY\tx\ty\tmsec"
LEVELS = [round(pct * 255 / 100) for pct in range(0, 101, 10)]


def _csv(hour, rows):
    """ZRO export; *rows* are (r, g, b, Y, x, y), five seconds apart."""
    lines = [HEADER]
    for i, (r, g, b, nits, x, y) in enumerate(rows):
        lines.append(
            f"01/01/2024 {hour}:00:{i * 5:02d}\t{r}\t{g}\t{b}\t{nits:.4f}\t{x}\t{y}\t50"
        )
    return "\n".join(lines).encode()


def _ramp(peak, gamma, xy):
    """Grayscale ramp on a zero-black power curve: Y = peak * V**gamma."""
    return [(v, v, v, peak * (v / 255) ** gamma, *xy) for v in LEVELS]


# Uncalibrated: 250-nit, flat gamma, blue tint.
PRE_RAMP = _ramp(250.0, 1.8, (0.2900, 0.3100))
# Perfect: the SDR target with a zero black floor is 120 * V**2.2 (calcore/targets.py), D65.
POST_RAMP = _ramp(120.0, 2.2, D65)
WHITE = [(255, 255, 255, 120.0, *D65)]
WB = [(v, v, v, 120.0 * (v / 255) ** 2.2, *D65) for v in (204, 77)]
GAMMA = [(v, v, v, 120.0 * (v / 255) ** 2.2, *D65) for v in (51, 102, 153, 204)]
CMS = [
    (255, 0, 0, 25.5, 0.64, 0.33),
    (0, 255, 0, 85.8, 0.30, 0.60),
    (0, 0, 255, 8.7, 0.15, 0.06),
]


@pytest.fixture
def client():
    return TestClient(server.app)


def _import(client, sid, hour, rows):
    resp = client.post(
        f"/api/session/{sid}/import/zro",
        files={"file": ("m.csv", _csv(hour, rows), "text/csv")},
    )
    assert resp.status_code == 200, resp.text


def _next(client, sid):
    resp = client.post(f"/api/session/{sid}/next")
    assert resp.status_code == 200, resp.text


def _session_at(client, step):
    """Drive the real API to *step*, importing that step's data."""
    sid = client.post("/api/session", json={"tv_key": "u8g"}).json()["id"]
    client.post(f"/api/session/{sid}/mode", json={"mode": "SDR"})
    client.post(f"/api/session/{sid}/prepared")
    for i, (name, rows) in enumerate(
        [
            ("pre_grayscale", PRE_RAMP),
            ("luminance", WHITE),
            ("white_balance", WB),
            ("gamma", GAMMA),
            ("color_tuner", CMS),
            ("post_grayscale", POST_RAMP),
        ]
    ):
        _import(client, sid, 12 + i, rows)
        if name == step:
            break
        _next(client, sid)
    assert server.store.sessions[sid]["step"] == step
    client.post(
        f"/api/session/{sid}/llm/configure",
        json={"endpoint": "http://localhost:4000", "model": "test-model"},
    )
    return sid


def _spy_analyze(monkeypatch):
    seen = []
    real = server._calcore_analyze

    def spy(patches, cfg, white_point=None):
        summary = real(patches, cfg, white_point)
        seen.append(SimpleNamespace(patches=patches, summary=summary))
        return summary

    monkeypatch.setattr(server, "_calcore_analyze", spy)
    return seen


def _fake_urlopen(monkeypatch):
    plan = {"adjustments": [], "next_step": "verify", "confidence": 0.9}
    body = json.dumps({"choices": [{"message": {"content": json.dumps(plan)}}]})
    response = MagicMock()
    response.__enter__.return_value.read.return_value = body.encode()
    mock = MagicMock(return_value=response)
    monkeypatch.setattr("urllib.request.urlopen", mock)
    return mock


class _InlineThread:
    def __init__(self, target, args=(), kwargs=None, daemon=None):
        self._run = lambda: target(*args, **(kwargs or {}))

    def start(self):
        self._run()


def _rows(patches):
    return sorted((p.r_target, p.g_target, p.b_target, round(p.meas_xyz[1], 4)) for p in patches)


def _expected(*groups):
    return sorted((r, g, b, round(nits, 4)) for rows in groups for r, g, b, nits, *_ in rows)


def test_next_settings_converges_on_post_ramp_only(client, monkeypatch):
    sid = _session_at(client, "post_grayscale")
    seen = _spy_analyze(monkeypatch)
    _fake_urlopen(monkeypatch)

    resp = client.post(f"/api/session/{sid}/next-settings")

    assert resp.status_code == 200
    assert resp.json()["next_settings"]["source"] == "converged"
    assert seen[-1].summary.meta["measured_peak_y"] == pytest.approx(120.0)
    assert _rows(seen[-1].patches) == _expected(POST_RAMP)


def test_auto_insight_prompt_excludes_pre_calibration_rows(client, monkeypatch):
    sid = _session_at(client, "post_grayscale")
    seen = _spy_analyze(monkeypatch)
    urlopen = _fake_urlopen(monkeypatch)
    monkeypatch.setattr(server, "threading", SimpleNamespace(Thread=_InlineThread))

    server._maybe_trigger_llm(sid, server.store.sessions[sid])

    assert _rows(seen[0].patches) == _expected(POST_RAMP)
    prompt = json.loads(urlopen.call_args_list[0].args[0].data)["messages"][-1]["content"]
    assert "250.0" not in prompt
    assert '"grayscale_count": 11' in prompt


def test_llm_run_uses_current_step_with_measured_white(client, monkeypatch):
    sid = _session_at(client, "gamma")
    seen = _spy_analyze(monkeypatch)
    _fake_urlopen(monkeypatch)
    monkeypatch.setattr(server, "threading", SimpleNamespace(Thread=_InlineThread))

    assert client.post(f"/api/session/{sid}/llm/run").status_code == 200

    assert _rows(seen[0].patches) == _expected(WHITE, GAMMA)
    assert seen[0].summary.meta["measured_peak_y"] == pytest.approx(120.0)


def test_suggested_patches_uses_post_ramp_only(client, monkeypatch):
    sid = _session_at(client, "post_grayscale")
    seen = _spy_analyze(monkeypatch)
    monkeypatch.setattr(server, "_query_patch_optimization", lambda *a, **k: None)

    assert client.get(f"/api/session/{sid}/suggested-patches").status_code == 200

    assert _rows(seen[-1].patches) == _expected(POST_RAMP)


def test_post_step_without_post_ramp_does_not_fall_back_to_pre(client):
    sid = _session_at(client, "color_tuner")
    _next(client, sid)

    resp = client.post(f"/api/session/{sid}/next-settings")

    assert resp.status_code == 400


def test_luminance_step_before_any_reading_uses_pre_ramp(client):
    sid = _session_at(client, "pre_grayscale")
    _next(client, sid)

    selected = get_phase_measurements(server.store.sessions[sid])

    assert [m.stimulus_rgb[0] for m in selected] == LEVELS


# ── selector unit behaviour ──────────────────────────────────────────────────


def _m(level, nits, ts):
    X, Y, Z = xyY_to_xyz(*D65, nits)
    return Measurement(
        label="g",
        X=X,
        Y=Y,
        Z=Z,
        x=D65[0],
        y=D65[1],
        stimulus_rgb=(level, level, level),
        timestamp=ts,
    )


def _picked(session):
    return [(m.stimulus_rgb[0], m.Y) for m in get_phase_measurements(session)]


def test_selector_takes_latest_contiguous_pass():
    session = {
        "step": "report",
        "post_measurements": [
            _m(0, 0.0, "2024-01-01T10:00:00"),
            _m(128, 50.0, "2024-01-01T10:00:05"),
            _m(255, 250.0, "2024-01-01T10:00:10"),
            _m(0, 0.0, "2024-01-01T11:00:00"),
            _m(128, 22.0, "2024-01-01T11:00:05"),
            _m(255, 120.0, "2024-01-01T11:00:10"),
        ],
    }
    assert _picked(session) == [(0, 0.0), (128, 22.0), (255, 120.0)]


def test_selector_keeps_references_when_latest_pass_is_a_repatch():
    session = {
        "step": "report",
        "post_measurements": [
            _m(0, 0.0, "2024-01-01T10:00:00"),
            _m(128, 50.0, "2024-01-01T10:00:05"),
            _m(255, 120.0, "2024-01-01T10:00:10"),
            _m(128, 22.0, "2024-01-01T11:00:00"),
        ],
    }
    assert _picked(session) == [(0, 0.0), (255, 120.0), (128, 22.0)]


def test_selector_does_not_truncate_a_ramp_longer_than_the_setting():
    session = {
        "step": "post_grayscale",
        "grayscale_ramp_steps": 11,
        "post_measurements": [
            _m(round(i * 255 / 20), i * 6.0, f"2024-01-01T10:00:{i:02d}") for i in range(21)
        ],
    }
    assert len(_picked(session)) == 21


def test_selector_keeps_latest_reading_per_patch():
    session = {
        "step": "luminance",
        "lum_measurements": [
            _m(255, 150.0, "2024-01-01T10:00:00"),
            _m(255, 120.0, "2024-01-01T10:00:05"),
        ],
    }
    assert _picked(session) == [(255, 120.0)]


def test_selector_handles_untimestamped_readings():
    session = {"step": "pre_grayscale", "pre_measurements": [_m(255, 250.0, "")]}
    assert _picked(session) == [(255, 250.0)]


def test_selector_returns_nothing_for_empty_session():
    assert get_phase_measurements({"step": "gamma"}) == []
