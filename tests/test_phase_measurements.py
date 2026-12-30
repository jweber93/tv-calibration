"""Phase-aware measurement selection for the LLM/analysis paths (#726)."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

import server
from calcore.colour import xyY_to_xyz
from calcore.models import SDR_TARGET, Measurement
from calibrator.utils import get_phase_measurements, get_phase_patch_count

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
RAMP21 = [round(pct * 255 / 100) for pct in range(0, 101, 5)]
CMS = [
    (255, 0, 0, 25.5, 0.64, 0.33),
    (0, 255, 0, 85.8, 0.30, 0.60),
    (0, 0, 255, 8.7, 0.15, 0.06),
]
CMS6 = CMS + [
    (0, 255, 255, 94.5, 0.225, 0.329),
    (255, 0, 255, 34.2, 0.321, 0.154),
    (255, 255, 0, 111.3, 0.419, 0.505),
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
            ("color_tuner", CMS6),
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

    def spy(patches, cfg, white_point=None, **kwargs):
        summary = real(patches, cfg, white_point, **kwargs)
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

    # The luminance white normalises the gamma pass but is not scored with it.
    assert _rows(seen[0].patches) == _expected(GAMMA)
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


# ── step references, completeness and incremental re-measures ────────────────

TINT = (0.2900, 0.3100)
BLACK = 0.024


def _bt1886(level, peak=120.0, black=BLACK):
    root_w, root_b = peak ** (1 / 2.2), black ** (1 / 2.2)
    nits = ((root_w - root_b) * level / 255 + root_b) ** 2.2
    return (level, level, level, nits, *D65)


def _at(client, step, lum_xy=D65, black=0.0):
    """Session sitting on *step* with nothing imported for that step yet."""
    sid = client.post("/api/session", json={"tv_key": "u8g"}).json()["id"]
    client.post(f"/api/session/{sid}/mode", json={"mode": "SDR"})
    client.post(f"/api/session/{sid}/prepared")
    pre = [_bt1886(v, black=black) for v in LEVELS] if black else PRE_RAMP
    stages = [
        ("pre_grayscale", pre),
        ("luminance", [(255, 255, 255, 120.0, *lum_xy)]),
        ("white_balance", WB),
        ("gamma", GAMMA),
        ("color_tuner", CMS6),
        ("post_grayscale", POST_RAMP),
    ]
    for hour, (name, rows) in enumerate(stages, start=12):
        if name == step:
            break
        _import(client, sid, hour, rows)
        _next(client, sid)
    assert server.store.sessions[sid]["step"] == step
    return sid


def _configure(client, sid):
    # Called after the last import, so no auto-insight thread races the mocks.
    client.post(
        f"/api/session/{sid}/llm/configure",
        json={"endpoint": "http://localhost:4000", "model": "test-model"},
    )


def _next_settings(client, sid):
    _configure(client, sid)
    resp = client.post(f"/api/session/{sid}/next-settings")
    assert resp.status_code == 200, resp.text
    return resp.json()["next_settings"]


@pytest.mark.parametrize(
    "step,rows", [("white_balance", WB), ("gamma", GAMMA), ("color_tuner", CMS6)]
)
def test_pre_adjustment_luminance_white_is_not_scored(client, monkeypatch, step, rows):
    sid = _at(client, step, lum_xy=TINT)
    _import(client, sid, 20, rows)
    seen = _spy_analyze(monkeypatch)
    _fake_urlopen(monkeypatch)

    _next_settings(client, sid)

    assert _rows(seen[-1].patches) == _expected(rows)
    assert seen[-1].summary.meta["measured_peak_y"] == pytest.approx(120.0)
    if step == "white_balance":
        assert seen[-1].summary.grayscale_max_de < 0.01


def test_wb_keeps_latest_reading_of_each_patch_across_time_gaps(client, monkeypatch):
    sid = _at(client, "white_balance")
    bad_gain = (204, 204, 204, WB[0][3], 0.2950, 0.3150)
    _import(client, sid, 20, [bad_gain])
    _import(client, sid, 21, [WB[1]])
    seen = _spy_analyze(monkeypatch)
    _fake_urlopen(monkeypatch)

    assert _next_settings(client, sid)["source"] == "llm"
    assert _rows(seen[-1].patches) == _expected([bad_gain, WB[1]])


def test_cms_single_colour_remeasure_keeps_the_other_colours(client, monkeypatch):
    sid = _at(client, "color_tuner")
    bad_blue = (0, 0, 255, 8.7, 0.20, 0.15)
    _import(client, sid, 20, [*CMS6[:2], bad_blue, *CMS6[3:]])
    fixed_red = (255, 0, 0, 25.6, 0.64, 0.33)
    _import(client, sid, 21, [fixed_red])
    seen = _spy_analyze(monkeypatch)
    _fake_urlopen(monkeypatch)

    _next_settings(client, sid)

    assert _rows(seen[-1].patches) == _expected([fixed_red, CMS6[1], bad_blue, *CMS6[3:]])


def _llm_run_calls(client, monkeypatch, sid):
    _configure(client, sid)
    urlopen = _fake_urlopen(monkeypatch)
    monkeypatch.setattr(server, "_query_next_patch_strategy", lambda *a, **k: None)
    monkeypatch.setattr(server, "threading", SimpleNamespace(Thread=_InlineThread))
    assert client.post(f"/api/session/{sid}/llm/run").status_code == 200
    return urlopen.call_count


@pytest.mark.parametrize(
    "step,imports",
    [
        ("luminance", [WHITE]),
        ("white_balance", [WB]),
        ("gamma", [GAMMA]),
        ("color_tuner", [CMS6, CMS6[:1]]),
    ],
)
def test_complete_step_is_not_deferred(client, monkeypatch, step, imports):
    sid = _at(client, step)
    for hour, rows in enumerate(imports, start=20):
        _import(client, sid, hour, rows)

    assert _llm_run_calls(client, monkeypatch, sid) == 1


@pytest.mark.parametrize(
    "step,rows",
    [("white_balance", WB[:1]), ("gamma", GAMMA[:2]), ("color_tuner", CMS6[:5])],
)
def test_incomplete_step_is_still_deferred(client, monkeypatch, step, rows):
    sid = _at(client, step)
    _import(client, sid, 20, rows)

    assert _llm_run_calls(client, monkeypatch, sid) == 0


def test_gamma_uses_the_measured_black_floor(client, monkeypatch):
    sid = _at(client, "gamma", black=BLACK)
    _import(client, sid, 20, [_bt1886(v) for v in (51, 102, 153, 204)])
    seen = _spy_analyze(monkeypatch)
    _fake_urlopen(monkeypatch)

    result = _next_settings(client, sid)

    assert seen[-1].summary.meta["measured_black_y"] == pytest.approx(BLACK, abs=1e-4)
    assert seen[-1].summary.grayscale_max_de < 0.01
    assert result["source"] == "converged"


def test_suggested_patches_includes_latest_colour_readings(client, monkeypatch):
    sid = _at(client, "post_grayscale")
    _import(client, sid, 20, POST_RAMP)
    _next(client, sid)
    assert client.post(f"/api/session/{sid}/jump", json={"step_index": 8}).status_code == 200
    assert server.store.sessions[sid]["step"] == "suggested_patches"
    seen = _spy_analyze(monkeypatch)
    monkeypatch.setattr(server, "_query_patch_optimization", lambda *a, **k: None)
    _configure(client, sid)

    assert client.get(f"/api/session/{sid}/suggested-patches").status_code == 200

    assert _rows(seen[-1].patches) == _expected(POST_RAMP, CMS6)
    assert len(seen[-1].summary.color_rows) == len(CMS6)


def test_partial_ramp_without_white_uses_the_luminance_white(client, monkeypatch):
    sid = _at(client, "post_grayscale")
    _import(client, sid, 20, [POST_RAMP[5]])
    seen = _spy_analyze(monkeypatch)
    _fake_urlopen(monkeypatch)

    _next_settings(client, sid)

    assert seen[-1].summary.meta["measured_peak_y"] == pytest.approx(120.0)


def test_selector_does_not_merge_an_older_export_appended_later():
    older = [_m(v, float(i), f"2024-01-01T10:00:{i:02d}") for i, v in enumerate(LEVELS)]
    newer = _m(13, 9.0, "2026-01-01T10:00:00")
    picked = _picked({"step": "report", "post_measurements": [newer, *older]})
    assert [level for level, _ in picked] == LEVELS


@pytest.mark.parametrize("stamp", ["", "not-a-date"])
def test_selector_takes_trailing_untimestamped_readings_as_latest(stamp):
    session = {
        "step": "report",
        "post_measurements": [
            _m(0, 0.0, "2024-01-01T10:00:00"),
            _m(255, 250.0, "2024-01-01T10:00:05"),
            _m(0, 0.0, stamp),
            _m(255, 120.0, stamp),
        ],
    }
    assert _picked(session) == [(0, 0.0), (255, 120.0)]


def _stamped(levels, peak, stamp):
    return [
        _m(v, peak * (v / 255) ** 2.2, f"{stamp}:{i:02d}" if stamp else "")
        for i, v in enumerate(levels)
    ]


@pytest.mark.parametrize(
    "steps,older,newer",
    [
        # Latest pass misses a level of the configured ramp (90%).
        (11, (LEVELS, "2026-01-01T10:00"), (LEVELS[:9] + LEVELS[10:], "2026-01-01T11:00")),
        # Complete 11-point pass while the setting asks for 21.
        (21, (RAMP21, "2026-01-01T10:00"), (LEVELS, "2026-01-01T11:00")),
        # Partial older export appended after a newer one.
        (11, (LEVELS, "2026-01-01T10:00"), ([0, 128, 255], "2024-01-01T10:00")),
        # Partial untimestamped pass appended after a timed one.
        (11, (LEVELS, "2026-01-01T10:00"), ([0, 255], "")),
        # Single-patch re-measure: analysed alone, as /report does.
        (11, (LEVELS, "2026-01-01T10:00"), ([128], "2026-01-01T11:00")),
    ],
)
def test_selector_never_pulls_an_earlier_pass_into_the_latest(steps, older, newer):
    latest = _stamped(newer[0], 120.0, newer[1])
    session = {
        "step": "report",
        "grayscale_ramp_steps": steps,
        "post_measurements": [*_stamped(older[0], 250.0, older[1]), *latest],
    }
    assert _picked(session) == [(m.stimulus_rgb[0], m.Y) for m in latest]


@pytest.mark.parametrize("bad", [0.0, float("nan"), float("inf")])
def test_invalid_earlier_white_is_not_used_as_a_reference(bad):
    session = {
        "step": "report",
        "target": SDR_TARGET,
        "post_measurements": [
            _m(255, bad, "2024-01-01T10:00:00"),
            _m(128, 22.0, "2024-01-01T11:00:00"),
        ],
    }
    assert _picked(session) == [(128, 22.0)]


@pytest.mark.parametrize(
    "nits,source", [(250.0, "llm"), (131.0, "llm"), (50.0, "llm"), (125.0, "converged")]
)
def test_sdr_luminance_is_judged_against_the_configured_target(client, monkeypatch, nits, source):
    sid = _at(client, "luminance")
    _import(client, sid, 20, [(255, 255, 255, nits, *D65)])
    urlopen = _fake_urlopen(monkeypatch)

    assert _next_settings(client, sid)["source"] == source
    gate = client.get(f"/api/session/{sid}").json()["quality_gates"]["luminance"]
    assert gate["passed"] is (source == "converged")
    if source == "llm":
        prompt = json.loads(urlopen.call_args.args[0].data)["messages"][-1]["content"]
        assert f'"measured_peak_y": {nits}' in prompt
        assert '"target_peak_y": 120' in prompt


def test_llm_run_at_luminance_sends_reading_and_target(client, monkeypatch):
    sid = _at(client, "luminance")
    _import(client, sid, 20, [(255, 255, 255, 250.0, *D65)])
    _configure(client, sid)
    urlopen = _fake_urlopen(monkeypatch)
    monkeypatch.setattr(server, "threading", SimpleNamespace(Thread=_InlineThread))

    assert client.post(f"/api/session/{sid}/llm/run").status_code == 200

    prompt = json.loads(urlopen.call_args.args[0].data)["messages"][-1]["content"]
    assert '"measured_peak_y": 250.0' in prompt
    assert '"target_peak_y": 120' in prompt


@pytest.mark.parametrize("code", [191, 217])
def test_wb_scores_the_latest_reading_of_each_role(client, monkeypatch, code):
    sid = _at(client, "white_balance")
    _import(client, sid, 20, [(code, code, code, 70.0, *TINT)])
    _import(client, sid, 21, WB)
    seen = _spy_analyze(monkeypatch)
    _fake_urlopen(monkeypatch)

    assert _next_settings(client, sid)["source"] == "converged"
    assert _rows(seen[-1].patches) == _expected(WB)


def test_two_gain_readings_do_not_complete_white_balance(client, monkeypatch):
    sid = _at(client, "white_balance")
    _import(client, sid, 20, [(191, 191, 191, 63.0, *D65), WB[0]])

    assert _llm_run_calls(client, monkeypatch, sid) == 0


def test_gamma_scores_only_the_workflow_levels(client, monkeypatch):
    sid = _at(client, "gamma")
    off = [(v, v, v, 120.0 * (v / 255) ** 2.6, *D65) for v in (77, 128, 179)]
    _import(client, sid, 20, sorted([*GAMMA, *off]))
    seen = _spy_analyze(monkeypatch)
    _fake_urlopen(monkeypatch)

    assert _next_settings(client, sid)["source"] == "converged"
    assert _rows(seen[-1].patches) == _expected(GAMMA)


def test_off_level_gamma_readings_do_not_complete_the_step(client, monkeypatch):
    sid = _at(client, "gamma")
    _import(client, sid, 20, [_bt1886(v, black=0.0) for v in (13, 26, 38, 64)])

    assert _llm_run_calls(client, monkeypatch, sid) == 0


def test_color_tuner_without_tv_key_keeps_the_sweep_heuristic():
    assert get_phase_patch_count({"step": "color_tuner"}) is None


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


# ── partial re-measure preservation & step-completeness gating (#823) ────────


def test_partial_remeasure_at_post_grayscale_keeps_report_levels(client, monkeypatch):
    """Single-patch re-measure >45s after a full ramp keeps the other 10 levels."""
    sid = _at(client, "post_grayscale")
    bad_mid = (POST_RAMP[5][0], POST_RAMP[5][1], POST_RAMP[5][2], POST_RAMP[5][3], *TINT)
    initial_ramp = [*POST_RAMP[:5], bad_mid, *POST_RAMP[6:]]
    _import(client, sid, 20, initial_ramp)
    assert client.get(f"/api/session/{sid}/report").json()["post_cal"]["max_de"] > 2.0

    # Re-measure only 50% Gray one hour (>45s) later with corrected chromaticity.
    _import(client, sid, 21, [POST_RAMP[5]])

    report = client.get(f"/api/session/{sid}/report").json()
    assert len(report["post_cal"]["measurements"]) == len(LEVELS)
    assert report["post_cal"]["max_de"] < 0.1

    view = client.get(f"/api/session/{sid}").json()
    assert view["quality_gates"]["post_grayscale"]["passed"] is True
    assert view["quality_gates"]["post_grayscale"]["score"] == len(LEVELS)
    assert view["grayscale_data"]["done"] == len(LEVELS)
    assert len(view["grayscale_data"]["measurements"]) == len(LEVELS)

    seen = _spy_analyze(monkeypatch)
    _fake_urlopen(monkeypatch)
    pred = _next_settings(client, sid)
    assert pred["source"] == "converged"
    assert _rows(seen[-1].patches) == _expected(POST_RAMP)

    assert client.post(f"/api/session/{sid}/next").status_code == 200


def test_repass_repatch_single_patch_keeps_prior_ramp_levels(client):
    """POST /repass (repatch) + single-patch import must merge, not wipe post_measurements."""
    from calibrator.quality import step_quality
    from calibrator.profiles import TV_PROFILES
    from calibrator.reports import report_payload
    from calibrator.session import deserialize_session, serialize_session

    sid = _at(client, "post_grayscale")
    bad_mid = (POST_RAMP[5][0], POST_RAMP[5][1], POST_RAMP[5][2], POST_RAMP[5][3], *TINT)
    _import(client, sid, 20, [*POST_RAMP[:5], bad_mid, *POST_RAMP[6:]])
    _next(client, sid)
    assert server.store.sessions[sid]["step"] == "report"

    repass = client.post(
        f"/api/session/{sid}/repass",
        json={"action": "repatch", "patches": ["50% Gray"], "reason": "50% gray off target"},
    )
    assert repass.status_code == 200
    assert server.store.sessions[sid]["step"] == "post_grayscale"

    _import(client, sid, 21, [POST_RAMP[5]])

    report = client.get(f"/api/session/{sid}/report").json()
    assert len(report["post_cal"]["measurements"]) == len(LEVELS)
    assert report["post_cal"]["max_de"] < 0.1

    gate = client.get(f"/api/session/{sid}").json()["quality_gates"]["post_grayscale"]
    assert gate["passed"] is True
    assert gate["score"] == len(LEVELS)

    # Survives persistence round-trip (server restart).
    reloaded = deserialize_session(serialize_session(server.store.sessions[sid]))
    assert len(report_payload(reloaded)["post_cal"]["measurements"]) == len(LEVELS)
    assert step_quality(reloaded, TV_PROFILES["u8g"])["post_grayscale"]["passed"] is True

    assert client.post(f"/api/session/{sid}/next").status_code == 200


def test_partial_remeasure_at_report_step_keeps_report_levels(client):
    """Importing a 1-patch re-measure directly at report keeps prior ramp levels."""
    sid = _at(client, "post_grayscale")
    bad_mid = (POST_RAMP[5][0], POST_RAMP[5][1], POST_RAMP[5][2], POST_RAMP[5][3], *TINT)
    _import(client, sid, 20, [*POST_RAMP[:5], bad_mid, *POST_RAMP[6:]])
    _next(client, sid)
    assert server.store.sessions[sid]["step"] == "report"

    _import(client, sid, 21, [POST_RAMP[5]])

    report = client.get(f"/api/session/{sid}/report").json()
    assert len(report["post_cal"]["measurements"]) == len(LEVELS)
    assert report["post_cal"]["max_de"] < 0.1
    gate = client.get(f"/api/session/{sid}").json()["quality_gates"]["post_grayscale"]
    assert gate["passed"] is True
    assert gate["score"] == len(LEVELS)


def test_partial_remeasure_at_pre_grayscale_keeps_report_levels(client):
    """Single-patch re-measure >45s after a full pre-cal ramp keeps all 11 levels."""
    sid = _at(client, "pre_grayscale")
    _import(client, sid, 12, PRE_RAMP)
    _import(client, sid, 13, [POST_RAMP[5]])

    report = client.get(f"/api/session/{sid}/report").json()
    assert len(report["pre_cal"]["measurements"]) == len(LEVELS)
    gate = client.get(f"/api/session/{sid}").json()["quality_gates"]["pre_grayscale"]
    assert gate["passed"] is True
    assert gate["score"] == len(LEVELS)
    assert client.post(f"/api/session/{sid}/next").status_code == 200


def test_partial_remeasure_does_not_hide_other_bad_patch(client, monkeypatch):
    """Re-measuring one bad patch keeps another untouched bad patch visible to /next-settings."""
    sid = _at(client, "post_grayscale")
    bad_50 = (POST_RAMP[5][0], POST_RAMP[5][1], POST_RAMP[5][2], POST_RAMP[5][3], *TINT)
    bad_70 = (POST_RAMP[7][0], POST_RAMP[7][1], POST_RAMP[7][2], POST_RAMP[7][3], *TINT)
    _import(client, sid, 20, [*POST_RAMP[:5], bad_50, POST_RAMP[6], bad_70, *POST_RAMP[8:]])
    _import(client, sid, 21, [POST_RAMP[5]])

    urlopen = _fake_urlopen(monkeypatch)
    pred = _next_settings(client, sid)

    assert pred["converged"] is False
    assert pred["source"] == "llm"
    assert urlopen.call_count == 1


def test_full_new_ramp_replaces_merged_ramp(client):
    """A subsequent full ramp replaces a previously merged ramp cleanly."""
    sid = _at(client, "post_grayscale")
    _import(client, sid, 20, PRE_RAMP)
    _import(client, sid, 21, [POST_RAMP[5]])
    _import(client, sid, 22, POST_RAMP)

    report = client.get(f"/api/session/{sid}/report").json()
    assert len(report["post_cal"]["measurements"]) == len(LEVELS)
    assert report["post_cal"]["max_de"] < 0.1
    assert server.store.sessions[sid].get("merged_grayscale_buckets") == []


def test_two_sequential_partial_remeasures_preserve_all_ramp_levels(client):
    """Two separate >45s partial re-measures update both patches without losing the ramp."""
    sid = _at(client, "post_grayscale")
    bad_50 = (POST_RAMP[5][0], POST_RAMP[5][1], POST_RAMP[5][2], POST_RAMP[5][3], *TINT)
    bad_70 = (POST_RAMP[7][0], POST_RAMP[7][1], POST_RAMP[7][2], POST_RAMP[7][3], *TINT)
    _import(client, sid, 20, [*POST_RAMP[:5], bad_50, POST_RAMP[6], bad_70, *POST_RAMP[8:]])

    _import(client, sid, 21, [POST_RAMP[5]])
    _import(client, sid, 22, [POST_RAMP[7]])

    report = client.get(f"/api/session/{sid}/report").json()
    assert len(report["post_cal"]["measurements"]) == len(LEVELS)
    assert report["post_cal"]["max_de"] < 0.1
    gate = client.get(f"/api/session/{sid}").json()["quality_gates"]["post_grayscale"]
    assert gate["passed"] is True
    assert gate["score"] == len(LEVELS)


def test_partial_remeasure_at_nearby_code_replaces_stale_level(client, monkeypatch):
    """Re-measuring 50% at code 130 (51%) replaces the stale 50% (128) reading (#827)."""
    sid = _at(client, "post_grayscale")
    bad_mid = (POST_RAMP[5][0], POST_RAMP[5][1], POST_RAMP[5][2], POST_RAMP[5][3], *TINT)
    _import(client, sid, 20, [*POST_RAMP[:5], bad_mid, *POST_RAMP[6:]])
    assert client.get(f"/api/session/{sid}/report").json()["post_cal"]["max_de"] > 2.0

    # Code 130 decodes to 51.0% in 8-bit full range (1% off the 50% ramp level).
    remeasured_50 = (130, 130, 130, 120.0 * (130 / 255) ** 2.2, *D65)
    _import(client, sid, 21, [remeasured_50])

    assert len(server.store.sessions[sid]["post_measurements"]) == len(LEVELS)

    report = client.get(f"/api/session/{sid}/report").json()
    assert len(report["post_cal"]["measurements"]) == len(LEVELS)
    assert report["post_cal"]["max_de"] < 0.1

    gate = client.get(f"/api/session/{sid}").json()["quality_gates"]["post_grayscale"]
    assert gate["passed"] is True
    assert gate["score"] == len(LEVELS)

    seen = _spy_analyze(monkeypatch)
    _fake_urlopen(monkeypatch)
    pred = _next_settings(client, sid)
    assert pred["source"] == "converged"
    assert _rows(seen[-1].patches) == _expected([*POST_RAMP[:5], remeasured_50, *POST_RAMP[6:]])


def test_partial_remeasure_keeps_off_ramp_level_separate(client):
    """An off-ramp reading (75%) must not overwrite neighbouring 70%/80% ramp levels (#827)."""
    sid = _at(client, "post_grayscale")
    _import(client, sid, 20, POST_RAMP)

    extra_75 = (191, 191, 191, 120.0 * (191 / 255) ** 2.2, *D65)
    _import(client, sid, 21, [extra_75])

    bucket_codes = sorted(m.stimulus_rgb[0] for m in server.store.sessions[sid]["post_measurements"])
    assert len(bucket_codes) == len(LEVELS) + 1
    assert LEVELS[7] in bucket_codes  # 70% preserved
    assert 191 in bucket_codes  # 75% kept separately
    assert LEVELS[8] in bucket_codes  # 80% preserved


def test_partial_remeasure_code_3_preserves_black_endpoint(client):
    """Near-black code 3 (1.2%) must not overwrite the 0% black reading (code 0) (#827)."""
    sid = _at(client, "post_grayscale", black=BLACK)
    assert server.store.sessions[sid]["signal_range"] == "full"
    bt_ramp = [_bt1886(v, black=BLACK) for v in LEVELS]
    _import(client, sid, 20, bt_ramp)

    near_black = (3, 3, 3, 0.05, *D65)
    _import(client, sid, 21, [near_black])

    bucket = server.store.sessions[sid]["post_measurements"]
    bucket_codes = sorted(m.stimulus_rgb[0] for m in bucket)
    assert len(bucket_codes) == len(LEVELS) + 1
    assert 0 in bucket_codes
    assert 3 in bucket_codes
    black_reading = next(m for m in bucket if m.stimulus_rgb[0] == 0)
    assert black_reading.Y == pytest.approx(BLACK)


def test_partial_remeasure_code_252_preserves_white_endpoint(client):
    """Near-white code 252 (98.8%) must not overwrite the 100% white reading (code 255) (#827)."""
    from calibrator.session import reference_peak_nits

    sid = _at(client, "post_grayscale")
    assert server.store.sessions[sid]["signal_range"] == "full"
    # Distinct ramp peak (115 nits) proves reference_peak_nits reads the ramp, not target default.
    ramp_115 = _ramp(115.0, 2.2, D65)
    _import(client, sid, 20, ramp_115)

    near_white = (252, 252, 252, 115.0 * (252 / 255) ** 2.2, *D65)
    _import(client, sid, 21, [near_white])

    session = server.store.sessions[sid]
    bucket = session["post_measurements"]
    bucket_codes = sorted(m.stimulus_rgb[0] for m in bucket)
    assert len(bucket_codes) == len(LEVELS) + 1
    assert 255 in bucket_codes
    assert 252 in bucket_codes
    assert reference_peak_nits(
        session, SDR_TARGET, ramp=bucket, use_luminance_step=False
    ) == pytest.approx(115.0)


def test_merge_grayscale_slot_key_respects_ramp_spacing_and_signal_range():
    """Slot matching snaps within tolerance and < half-step for 11/21/51-step & limited (#827)."""
    from calibrator.session import grayscale_levels_for_ramp, merge_grayscale_measurements

    # 21-step (5% spacing): 50% at 128 replaced by 130 (51.0%); 55% untouched.
    levels_21 = grayscale_levels_for_ramp(21)
    ramp_21 = [
        _m(v, 120.0 * (v / 255) ** 2.2, f"2024-01-01T10:00:{i:02d}")
        for i, v in enumerate(RAMP21)
    ]
    merged_21, did_merge = merge_grayscale_measurements(
        ramp_21, [_m(130, 26.5, "2024-01-01T11:00:00")], levels_21, signal_range="full"
    )
    assert did_merge is True
    assert len(merged_21) == 21
    codes_21 = {m.stimulus_rgb[0] for m in merged_21}
    assert 128 not in codes_21
    assert 130 in codes_21
    assert 140 in codes_21  # 55% intact

    # 51-step (2% spacing): 50% at 128 replaced by 129 (50.6%, dist 0.6 < 1.0 half-step),
    # while 130 (51.0%, exact midpoint between 50% and 52%) does not overwrite 50% or 52%.
    levels_51 = grayscale_levels_for_ramp(51)
    ramp_51_codes = [round(pct * 255 / 100) for pct in levels_51]
    ramp_51 = [
        _m(v, 120.0 * (v / 255) ** 2.2, f"2024-01-01T10:00:{i:02d}")
        for i, v in enumerate(ramp_51_codes)
    ]
    merged_51, _ = merge_grayscale_measurements(
        ramp_51, [_m(129, 26.0, "2024-01-01T11:00:00")], levels_51, signal_range="full"
    )
    assert len(merged_51) == 51
    assert 128 not in {m.stimulus_rgb[0] for m in merged_51}
    assert 129 in {m.stimulus_rgb[0] for m in merged_51}

    merged_51_mid, _ = merge_grayscale_measurements(
        ramp_51, [_m(130, 26.5, "2024-01-01T11:00:00")], levels_51, signal_range="full"
    )
    mid_codes = {m.stimulus_rgb[0] for m in merged_51_mid}
    assert 128 in mid_codes and 133 in mid_codes and 130 in mid_codes

    # Limited range 8-bit: 50% is code 126 (50.2%); 127 decodes to 50.7% (rounds to 51)
    # and must still replace the 50% slot.
    levels_11 = grayscale_levels_for_ramp(11)
    lim_codes = [round(16 + pct / 100 * (235 - 16)) for pct in levels_11]
    ramp_lim = [_m(v, 50.0, f"2024-01-01T10:00:{i:02d}") for i, v in enumerate(lim_codes)]
    merged_lim, did_merge_lim = merge_grayscale_measurements(
        ramp_lim, [_m(127, 25.0, "2024-01-01T11:00:00")], levels_11, signal_range="limited"
    )
    assert did_merge_lim is True
    assert len(merged_lim) == 11
    lim_result_codes = {m.stimulus_rgb[0] for m in merged_lim}
    assert 126 not in lim_result_codes
    assert 127 in lim_result_codes

    # Ramp endpoints (0% and 100%) only snap when within 0.5%: exact re-measures
    # (0 and 255) replace their endpoint, while near-black (2/3) and near-white
    # (252/253) stay separate.
    ramp_11 = [
        _m(v, 120.0 * (v / 255) ** 2.2, f"2024-01-01T10:00:{i:02d}")
        for i, v in enumerate(LEVELS)
    ]
    merged_exact_0, _ = merge_grayscale_measurements(
        ramp_11, [_m(0, 0.01, "2024-01-01T11:00:00")], levels_11, signal_range="full"
    )
    assert len(merged_exact_0) == 11
    assert next(m for m in merged_exact_0 if m.stimulus_rgb[0] == 0).Y == pytest.approx(0.01)

    merged_exact_100, _ = merge_grayscale_measurements(
        ramp_11, [_m(255, 118.0, "2024-01-01T11:00:00")], levels_11, signal_range="full"
    )
    assert len(merged_exact_100) == 11
    assert next(m for m in merged_exact_100 if m.stimulus_rgb[0] == 255).Y == pytest.approx(118.0)

    merged_near_endpoints, _ = merge_grayscale_measurements(
        ramp_11,
        [_m(2, 0.03, "2024-01-01T11:00:00"), _m(253, 117.0, "2024-01-01T11:00:05")],
        levels_11,
        signal_range="full",
    )
    near_codes = {m.stimulus_rgb[0] for m in merged_near_endpoints}
    assert len(merged_near_endpoints) == 13
    assert {0, 2, 253, 255}.issubset(near_codes)


@pytest.mark.parametrize(
    "step,rows",
    [
        ("pre_grayscale", [POST_RAMP[5]]),
        ("post_grayscale", [POST_RAMP[5]]),
        ("post_grayscale", POST_RAMP[:6]),
        ("white_balance", [WB[0]]),
        ("white_balance", [(191, 191, 191, 120.0 * (191 / 255) ** 2.2, *D65), WB[0]]),
        ("gamma", GAMMA[:2]),
    ],
)
def test_incomplete_step_returns_non_converged_and_next_stays_400(
    client, monkeypatch, step, rows
):
    """Incomplete measurements must not return converged and /next must stay 400."""
    sid = _at(client, step)
    _import(client, sid, 20, rows)
    urlopen = _fake_urlopen(monkeypatch)

    pred = _next_settings(client, sid)

    assert pred["converged"] is False
    assert pred["source"] == "incomplete"
    assert pred["convergence"]["complete"] is False
    assert urlopen.call_count == 0
    assert server.store.sessions[sid].get("llm_adjustment_rounds", []) == []
    assert client.post(f"/api/session/{sid}/next").status_code == 400


@pytest.mark.parametrize(
    "rows,expected_count,expected_missing",
    [
        (CMS, "3/6", ("Cyan", "Magenta", "Yellow")),
        (CMS6[:5], "5/6", ("Yellow",)),
    ],
)
def test_incomplete_color_tuner_returns_non_converged_and_next_stays_400(
    client, monkeypatch, rows, expected_count, expected_missing
):
    """Partial CMS passes (3/6, 5/6) return source=incomplete and /next rejects with 400 (#829)."""
    sid = _at(client, "color_tuner")
    _import(client, sid, 20, rows)
    urlopen = _fake_urlopen(monkeypatch)

    pred = _next_settings(client, sid)

    assert pred["converged"] is False
    assert pred["source"] == "incomplete"
    assert pred["convergence"]["complete"] is False
    assert urlopen.call_count == 0
    gate = client.get(f"/api/session/{sid}").json()["quality_gates"]["color_tuner"]
    assert gate["passed"] is False

    nxt = client.post(f"/api/session/{sid}/next")
    assert nxt.status_code == 400
    detail = nxt.json()["detail"]
    assert expected_count in detail
    for colour in expected_missing:
        assert colour in detail
    assert server.store.sessions[sid]["step"] == "color_tuner"


def test_color_tuner_advances_when_complete_or_skipped(client):
    """6/6 CMS (including split imports) advances; untouched 0/6 remains skippable (#829)."""
    # Untouched 0/6 stays skippable.
    sid_skip = _at(client, "color_tuner")
    assert client.post(f"/api/session/{sid_skip}/next").status_code == 200
    assert server.store.sessions[sid_skip]["step"] == "post_grayscale"

    # Partial 3/6 blocked, then importing the remaining 3/6 completes and advances.
    sid = _at(client, "color_tuner")
    _import(client, sid, 20, CMS6[:3])
    assert client.post(f"/api/session/{sid}/next").status_code == 400
    _import(client, sid, 21, CMS6[3:])
    nxt = client.post(f"/api/session/{sid}/next")
    assert nxt.status_code == 200
    assert nxt.json()["step"] == "post_grayscale"


def test_luminance_without_reading_returns_non_converged_and_next_stays_400(client, monkeypatch):
    """Luminance step with only pre-ramp data (0 lum readings) is incomplete."""
    sid = _at(client, "luminance")
    urlopen = _fake_urlopen(monkeypatch)

    pred = _next_settings(client, sid)

    assert pred["converged"] is False
    assert pred["source"] == "incomplete"
    assert urlopen.call_count == 0
    assert client.post(f"/api/session/{sid}/next").status_code == 400
