"""ArgyllCMS bridge readings are saved to the session (#838)."""
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import server as server_module
from calibrator.guidance import target_nits_for_colour, target_xy_for_colour
from calibrator.session import cms_patches
from server import app

COLOURS = ["Red", "Green", "Blue", "Cyan", "Magenta", "Yellow"]


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def sid(client):
    sid = client.post("/api/session", json={"tv_key": "u8g"}).json()["id"]
    client.post(f"/api/session/{sid}/mode", json={"mode": "SDR"})
    server_module.store.get(sid)["step"] = "color_tuner"
    server_module._zro_bridge.set("http://bridge.invalid:7070")
    return sid


def _xyz(x, y, nits):
    return {"X": x * nits / y, "Y": nits, "Z": (1 - x - y) * nits / y, "x": x, "y": y}


def _reading(sid, name="Red", **extra):
    target = server_module.store.get(sid)["target"]
    if name == "White":
        x, y = target.white_point_xy
        nits = 100.0
    else:
        x, y = target_xy_for_colour(target, name)
        nits = target_nits_for_colour(target, name)
    return {"ok": True, "method": "argyll", **_xyz(x, y, nits), **extra}


def _bridge(payload):
    resp = MagicMock()
    resp.json.return_value = payload
    return patch("server.httpx.post", return_value=resp)


def _measure(client, sid, payload):
    with _bridge(payload):
        resp = client.post("/api/bridge/measure", json={"session_id": sid})
    assert resp.status_code == 200
    return resp.json()


@pytest.mark.parametrize("signal_range,code_scale", [
    ("limited", "8bit"), ("full", "8bit"), ("full", "10bit"),
])
def test_each_colour_is_saved_with_its_label_and_codes(client, sid, signal_range, code_scale):
    session = server_module.store.get(sid)
    session["signal_range"], session["code_scale"] = signal_range, code_scale
    for name in COLOURS:
        body = _measure(client, sid, _reading(sid, name))
        assert (body["saved"], body["label"]) == (True, name)
    saved = server_module.store.get(sid)["cms_measurements"]
    assert [m.label for m in saved] == COLOURS
    assert [m.stimulus_rgb for m in saved] == [
        cms_patches(signal_range, code_scale)[c] for c in COLOURS
    ]


def test_scored_like_the_same_csv_reading(client, sid):
    reading = _reading(sid, "Green")
    body = _measure(client, sid, reading)
    other = client.post("/api/session", json={"tv_key": "u8g"}).json()["id"]
    client.post(f"/api/session/{other}/mode", json={"mode": "SDR"})
    server_module.store.get(other)["step"] = "color_tuner"
    r, g, b = cms_patches(
        server_module.store.get(other)["signal_range"], "8bit"
    )["Green"]
    csv = (
        "Date and time\tR\tG\tB\tY\tx\ty\tmsec\n"
        f"2026-01-01 10:00:00\t{r}\t{g}\t{b}\t{reading['Y']}\t{reading['x']}\t{reading['y']}\t500\n"
    )
    resp = client.post(f"/api/session/{other}/import/zro", files={"file": ("a.csv", csv)})
    assert resp.status_code == 200
    def scored(view):
        data = dict(view["cms_data"])
        data["measurements"] = [
            {k: v for k, v in m.items() if k != "timestamp"} for m in data["measurements"]
        ]
        return data

    assert scored(body["session"]) == scored(resp.json()["session"])


@pytest.mark.parametrize("payload", [
    {"ok": True, "method": "argyll", "X": 1.0, "Y": 1.0},
    {"ok": True, "method": "argyll", "X": "1", "Y": 1.0, "Z": 1.0, "x": 0.3, "y": 0.3},
    {"ok": True, "method": "argyll", "X": 0.0, "Y": 0.0, "Z": 0.0, "x": 0.0, "y": 0.0},
    {"ok": False, "method": "argyll", "error": "no meter"},
])
def test_invalid_reading_is_rejected(client, sid, payload):
    body = _measure(client, sid, payload)
    assert body["saved"] is False and body["reason"]
    assert server_module.store.get(sid)["cms_measurements"] == []
    assert client.get(f"/api/session/{sid}").status_code == 200


def test_white_on_screen_is_not_labelled_as_a_colour(client, sid):
    body = _measure(client, sid, _reading(sid, "White"))
    assert body["saved"] is False
    assert server_module.store.get(sid)["cms_measurements"] == []


def test_other_steps_are_not_saved(client, sid):
    server_module.store.get(sid)["step"] = "pre_grayscale"
    body = _measure(client, sid, _reading(sid))
    assert body["saved"] is False and "Color Tuner" in body["reason"]
    assert server_module.store.get(sid)["cms_measurements"] == []


def test_step_change_during_read_discards_reading(client, sid):
    reading = _reading(sid)

    def advance(*_args, **_kwargs):
        server_module.store.get(sid)["step"] = "post_grayscale"
        resp = MagicMock()
        resp.json.return_value = reading
        return resp

    with patch("server.httpx.post", side_effect=advance):
        body = client.post("/api/bridge/measure", json={"session_id": sid}).json()
    assert body["saved"] is False
    assert server_module.store.get(sid)["cms_measurements"] == []


def test_trigger_only_backend_is_unchanged(client, sid):
    payload = {"ok": True, "method": "pyautogui"}
    assert _measure(client, sid, payload) == payload
    assert server_module.store.get(sid)["cms_measurements"] == []


def test_without_session_id_response_is_passed_through(client, sid):
    reading = _reading(sid)
    with _bridge(reading):
        assert client.post("/api/bridge/measure", json={}).json() == reading


@pytest.mark.parametrize("body", [{}, {"session_id": True}])
def test_nan_reading_does_not_break_the_reply(client, sid, body):
    payload = {"ok": True, "method": "argyll", "X": float("nan"), "Y": 1.0, "Z": 1.0, "x": 0.3, "y": 0.3}
    body = {"session_id": sid} if body else {}
    with _bridge(payload):
        resp = client.post("/api/bridge/measure", json=body)
    assert resp.status_code == 200 and resp.json()["ok"] is False


@pytest.mark.parametrize("name,xy", [
    # Rec.709 and P3 panels measured against the BT.2020 HDR target.
    ("Red", (0.640, 0.330)), ("Green", (0.300, 0.600)), ("Blue", (0.150, 0.060)),
    ("Cyan", (0.225, 0.329)), ("Magenta", (0.321, 0.154)), ("Yellow", (0.419, 0.505)),
    ("Green", (0.265, 0.690)), ("Green", (0.279, 0.582)), ("Red", (0.500, 0.325)),
])
def test_narrow_gamut_panel_is_identified_against_bt2020(client, sid, name, xy):
    client.post(f"/api/session/{sid}/mode", json={"mode": "HDR10"})
    server_module.store.get(sid)["step"] = "color_tuner"
    body = _measure(client, sid, {"ok": True, "method": "argyll", **_xyz(*xy, 100.0)})
    assert (body["saved"], body.get("label")) == (True, name)


@pytest.mark.parametrize("values", [
    {**_xyz(0.33, 0.35, 100.0)},  # tinted white
    {"X": -1.0, "Y": 50.0, "Z": 5.0, "x": 0.64, "y": 0.33},
    {"X": 50.0, "Y": 50.0, "Z": 5.0, "x": 0.7, "y": 0.4},
])
def test_tinted_white_and_impossible_readings_are_rejected(client, sid, values):
    body = _measure(client, sid, {"ok": True, "method": "argyll", **values})
    assert body["saved"] is False
    assert server_module.store.get(sid)["cms_measurements"] == []


def test_saved_reading_wakes_session_event_clients(client, sid):
    events = server_module._fw_subscribe()
    try:
        _measure(client, sid, _reading(sid))
        assert events.get_nowait() == {"type": "session_updated"}
    finally:
        server_module._fw_unsubscribe(events)


@pytest.mark.parametrize("error,status", [
    (server_module.httpx.ReadTimeout("slow"), 504),
    (server_module.httpx.ConnectTimeout("down"), 502),
])
def test_bridge_timeouts(client, sid, error, status):
    with patch("server.httpx.post", side_effect=error) as post:
        assert client.post("/api/bridge/measure", json={"session_id": sid}).status_code == status
    assert post.call_args.kwargs["timeout"].read >= 25


@pytest.mark.parametrize("xy", [(0.272, 0.278), (0.52, 0.42)])  # cool white, orange
def test_off_hue_or_weak_colour_is_rejected(client, sid, xy):
    body = _measure(client, sid, {"ok": True, "method": "argyll", **_xyz(*xy, 100.0)})
    assert body["saved"] is False
    assert server_module.store.get(sid)["cms_measurements"] == []


# ── #849: import_meter_reading guard and save-path coverage ──────────────────


@pytest.mark.parametrize("key", ["X", "Y", "Z", "x", "y"])
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_values_are_rejected_before_saving(client, sid, key, value):
    reading = {**_reading(sid, "Red"), key: value}
    with pytest.raises(ValueError, match="invalid reading"):
        server_module.store.import_meter_reading(sid, reading, step="color_tuner")
    assert server_module.store.get(sid)["cms_measurements"] == []


def test_saved_reading_survives_load_sessions(client, sid):
    # TestClient(app) skips the startup lifespan that creates the store dir.
    server_module.SESSION_STORE_DIR.mkdir(parents=True, exist_ok=True)
    reading = _reading(sid, "Red")
    body = _measure(client, sid, reading)
    assert body["saved"] is True
    # Simulate a restart: drop the in-memory state, reload from disk.
    server_module.store.sessions.clear()
    server_module.store.load_sessions()
    reloaded = server_module.store.get(sid)["cms_measurements"]
    assert [m.label for m in reloaded] == ["Red"]
    assert (reloaded[0].X, reloaded[0].Y, reloaded[0].Z) == pytest.approx(
        (reading["X"], reading["Y"], reading["Z"])
    )
    assert (reloaded[0].x, reloaded[0].y) == pytest.approx((reading["x"], reading["y"]))
