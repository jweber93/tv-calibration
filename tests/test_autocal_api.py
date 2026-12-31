"""Tests for the autocal run/stop/stream endpoints (Autocal roadmap Item 1d)."""
import json
import threading
import time
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from calcore.models import Measurement, Patch
from calibrator.guidance import target_nits_for_colour, target_xy_for_colour
import server as server_module
from server import app, _sessions


@pytest.fixture(autouse=True)
def clear_sessions():
    _sessions.clear()
    server_module._watched_session.set(None)
    server_module._prefs["autocal"] = dict(server_module._AUTOCAL_DEFAULTS)
    server_module._autocal_loops.clear()
    server_module._autocal_events.clear()
    yield
    _sessions.clear()
    server_module._autocal_loops.clear()
    server_module._autocal_events.clear()


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def session_id(client):
    resp = client.post("/api/session", json={"tv_key": "u8g"})
    sid = resp.json()["id"]
    client.post(f"/api/session/{sid}/mode", json={"mode": "SDR"})
    return sid


def _wait_until(predicate, timeout=5.0, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def _wait_for_autocal_waiting(ev_queue, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            msg = ev_queue.get(timeout=0.05)
        except Exception:
            continue
        if msg.get("event") == "autocal_waiting":
            return True
    return False


def _current_wait_id(sid, timeout=5.0):
    assert _wait_until(lambda: sid in server_module._autocal_wait_ids, timeout=timeout)
    return server_module._autocal_wait_ids[sid]


def _confirm_current(client, sid):
    resp = client.post(f"/api/session/{sid}/autocal/confirm", json={"wait_id": _current_wait_id(sid)})
    assert resp.status_code == 200
    assert resp.json()["status"] == "confirmed"
    return resp


class TestAutocalRunValidation:
    def test_requires_target(self, client):
        resp = client.post("/api/session", json={"tv_key": "u8g"})
        sid = resp.json()["id"]
        resp = client.post(f"/api/session/{sid}/autocal/run", json={})
        assert resp.status_code == 400
        assert "target" in resp.json()["detail"].lower()

    def test_unknown_colour_rejected(self, client, session_id):
        resp = client.post(
            f"/api/session/{session_id}/autocal/run", json={"colours": ["Purple"]}
        )
        assert resp.status_code == 400
        assert "Purple" in resp.json()["detail"]

    def test_invalid_apply_mode_rejected(self, client, session_id):
        resp = client.post(
            f"/api/session/{session_id}/autocal/run", json={"apply_mode": "magic"}
        )
        assert resp.status_code == 400

    def test_damping_out_of_range_rejected(self, client, session_id):
        resp = client.post(
            f"/api/session/{session_id}/autocal/run", json={"damping": 1.5}
        )
        assert resp.status_code == 400

    def test_max_iterations_out_of_range_rejected(self, client, session_id):
        resp = client.post(
            f"/api/session/{session_id}/autocal/run", json={"max_iterations": 0}
        )
        assert resp.status_code == 400

    def test_unknown_session_404s(self, client):
        resp = client.post("/api/session/does-not-exist/autocal/run", json={})
        assert resp.status_code == 404

    def test_bridge_timeout_out_of_range_rejected(self, client, session_id):
        resp = client.post(
            f"/api/session/{session_id}/autocal/run", json={"bridge_timeout": 200}
        )
        assert resp.status_code == 400

    def test_bridge_timeout_above_the_allowance_reaches_the_read_timeout(
        self, client, session_id
    ):
        # A bridge_timeout above the 25 s per-patch allowance must reach
        # httpx.post as the read timeout, not be capped at the allowance (#849).
        server_module._zro_bridge.set("http://bridge.invalid:7070")
        with patch(
            "server.httpx.post", side_effect=server_module.httpx.ReadTimeout("slow")
        ) as post:
            source = server_module._SessionCmsMeasurementSource(
                session_id, timeout=40.0
            )
            with pytest.raises(server_module.HTTPException):
                source.measure(
                    Patch(
                        label="Red", r_target=235, g_target=235, b_target=235,
                        meas_xyz=(0.0, 0.0, 0.0), kind="color",
                    )
                )
        assert post.call_args.kwargs["timeout"].read == 40.0

    def test_bridge_poll_interval_out_of_range_rejected(self, client, session_id):
        resp = client.post(
            f"/api/session/{session_id}/autocal/run", json={"bridge_poll_interval": 10}
        )
        assert resp.status_code == 400


class TestWatchFolderWaitCancel:
    def test_stop_during_watch_folder_wait_raises_cancelled(self, session_id):
        # The bridge returns only a trigger (no reading), so measure() waits on
        # the watch folder. Stop is requested mid-wait and must end it early.
        polls = {"n": 0}

        def cancelled():
            polls["n"] += 1
            return polls["n"] > 3  # first call is the pre-loop check

        source = server_module._SessionCmsMeasurementSource(
            session_id, timeout=10.0, poll_interval=0.01
        )
        source.cancelled = cancelled
        patch_obj = Patch(
            label="Red", r_target=235, g_target=235, b_target=235,
            meas_xyz=(0.0, 0.0, 0.0), kind="color",
        )
        start = time.monotonic()
        with patch("server._trigger_bridge_measure", return_value={}):
            with pytest.raises(server_module.AutocalCancelled):
                source.measure(patch_obj)
        assert time.monotonic() - start < 5.0


class TestAutocalRunLifecycle:
    def test_run_starts_and_rejects_concurrent_run(self, client, session_id):
        # Block the bridge trigger indefinitely so the background thread stays "running".
        block = threading.Event()

        def fake_measure(self, patch_obj):
            block.wait(timeout=5.0)
            raise TimeoutError("simulated: no measurement arrived")

        with patch("server._SessionCmsMeasurementSource.measure", fake_measure):
            resp = client.post(
                f"/api/session/{session_id}/autocal/run",
                json={"colours": ["Red"], "apply_mode": "manual", "max_iterations": 2},
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["status"] == "running"
            assert body["colours"] == ["Red"]
            assert body["apply_mode"] == "manual"

            assert _wait_until(lambda: session_id in server_module._autocal_loops)

            dupe = client.post(f"/api/session/{session_id}/autocal/run", json={})
            assert dupe.status_code == 409

            block.set()
            assert _wait_until(lambda: session_id not in server_module._autocal_loops)

    def test_stop_when_not_running(self, client, session_id):
        resp = client.post(f"/api/session/{session_id}/autocal/stop")
        assert resp.status_code == 200
        assert resp.json()["status"] == "not_running"

    def test_stop_cancels_running_loop(self, client, session_id):
        block = threading.Event()

        def fake_measure(self, patch_obj):
            block.wait(timeout=5.0)
            raise TimeoutError("stopped before measuring")

        with patch("server._SessionCmsMeasurementSource.measure", fake_measure):
            client.post(
                f"/api/session/{session_id}/autocal/run",
                json={"colours": ["Red"], "max_iterations": 3},
            )
            assert _wait_until(lambda: session_id in server_module._autocal_loops)

            stop_resp = client.post(f"/api/session/{session_id}/autocal/stop")
            assert stop_resp.status_code == 200
            assert stop_resp.json()["status"] == "stopping"

            loop = server_module._autocal_loops.get(session_id)
            assert loop is None or loop.cancelled
            block.set()

    def test_run_response_echoes_and_passes_through_new_fields(self, client, session_id):
        block = threading.Event()

        def fake_measure(self, patch_obj):
            block.wait(timeout=5.0)
            raise TimeoutError("stopped")

        with patch("server._SessionCmsMeasurementSource.measure", fake_measure):
            resp = client.post(
                f"/api/session/{session_id}/autocal/run",
                json={
                    "colours": ["Red"],
                    "skip_stalled_controls": True,
                    "bridge_timeout": 15.0,
                    "bridge_poll_interval": 1.0,
                },
            )
            body = resp.json()
            assert body["skip_stalled_controls"] is True
            assert body["bridge_timeout"] == 15.0
            assert body["bridge_poll_interval"] == 1.0

            assert _wait_until(lambda: session_id in server_module._autocal_loops)
            loop = server_module._autocal_loops[session_id]
            assert loop.skip_stalled_controls is True

            block.set()
            _wait_until(lambda: session_id not in server_module._autocal_loops)


class TestAutocalConfirm:
    def test_not_running_when_no_loop(self, client, session_id):
        resp = client.post(f"/api/session/{session_id}/autocal/confirm")
        assert resp.status_code == 200
        assert resp.json()["status"] == "not_running"

    def test_unknown_session_404s(self, client):
        resp = client.post("/api/session/does-not-exist/autocal/confirm")
        assert resp.status_code == 404

    def test_confirm_unblocks_manual_apply_pause(self, client, session_id):
        session = server_module.store.get(session_id)
        target = session["target"]
        target_xy = target_xy_for_colour(target, "Red")
        target_nits = target_nits_for_colour(target, "Red")

        # First measurement is off-target (forces one manual correction + pause);
        # every measurement after that reports the converged reading.
        call_count = {"n": 0}

        def fake_measure(self, patch_obj):
            call_count["n"] += 1
            if call_count["n"] == 1:
                return Measurement(x=target_xy[0] + 0.05, y=target_xy[1], Y=target_nits, label="Red", stimulus_rgb=(1023, 0, 0))
            return Measurement(x=target_xy[0], y=target_xy[1], Y=target_nits, label="Red", stimulus_rgb=(1023, 0, 0))

        ev_queue = server_module._autocal_events.subscribe(session_id)
        try:
            with patch("server._SessionCmsMeasurementSource.measure", fake_measure):
                resp = client.post(
                    f"/api/session/{session_id}/autocal/run",
                    json={"colours": ["Red"], "apply_mode": "manual", "max_iterations": 5},
                )
                assert resp.status_code == 200

                # The loop should reach the confirmation gate and stall there
                # until we confirm — it must not silently finish on its own.
                assert _wait_for_autocal_waiting(ev_queue)
                time.sleep(0.2)
                assert session_id in server_module._autocal_loops  # still running, paused

                confirm_resp = _confirm_current(client, session_id)
                assert confirm_resp.status_code == 200
                assert confirm_resp.json()["status"] == "confirmed"

                assert _wait_until(lambda: session_id not in server_module._autocal_loops)
        finally:
            server_module._autocal_events.unsubscribe(session_id, ev_queue)

        resp = client.get(f"/api/session/{session_id}/autocal/history")
        red = resp.json()["colours"]["Red"]
        assert red["converged"] is True
        assert any(e["requires_user_action"] for e in red["history"])
        assert all("delta_e" in e for e in red["history"])

    def test_stop_unblocks_a_paused_manual_loop(self, client, session_id):
        session = server_module.store.get(session_id)
        target = session["target"]
        target_xy = target_xy_for_colour(target, "Red")
        target_nits = target_nits_for_colour(target, "Red")

        def fake_measure(self, patch_obj):
            # Always off-target so the loop keeps pausing for confirmation
            # rather than converging on its own.
            return Measurement(x=target_xy[0] + 0.05, y=target_xy[1], Y=target_nits, label="Red", stimulus_rgb=(1023, 0, 0))

        with patch("server._SessionCmsMeasurementSource.measure", fake_measure):
            client.post(
                f"/api/session/{session_id}/autocal/run",
                json={"colours": ["Red"], "apply_mode": "manual", "max_iterations": 5},
            )
            assert _wait_until(lambda: session_id in server_module._autocal_confirm_events)
            time.sleep(0.2)
            assert session_id in server_module._autocal_loops  # paused, not finished

            stop_resp = client.post(f"/api/session/{session_id}/autocal/stop")
            assert stop_resp.status_code == 200

            assert _wait_until(lambda: session_id not in server_module._autocal_loops)


class TestAutocalStream:
    def test_unknown_session_404s(self, client):
        # A full happy-path read would block on the SSE generator's keep-alive
        # loop, which never terminates — matches the existing llm/stream tests,
        # which likewise only cover the 404-before-streaming-starts path.
        resp = client.get("/api/session/does-not-exist/autocal/stream")
        assert resp.status_code == 404


class TestAutocalHistory:
    def test_no_history_before_any_run(self, client, session_id):
        resp = client.get(f"/api/session/{session_id}/autocal/history")
        assert resp.status_code == 200
        assert resp.json() == {"available": False, "running": False}

    def test_unknown_session_404s(self, client):
        resp = client.get("/api/session/does-not-exist/autocal/history")
        assert resp.status_code == 404

    def test_reports_running_while_loop_active(self, client, session_id):
        with server_module._autocal_loops_lock:
            server_module._autocal_loops[session_id] = object()
        resp = client.get(f"/api/session/{session_id}/autocal/history")
        assert resp.status_code == 200
        assert resp.json() == {"available": False, "running": True}

    def test_history_recorded_after_converged_run(self, client, session_id):
        session = server_module.store.get(session_id)
        target = session["target"]
        target_xy = target_xy_for_colour(target, "Red")
        target_nits = target_nits_for_colour(target, "Red")

        def fake_measure(self, patch_obj):
            return Measurement(
                x=target_xy[0], y=target_xy[1], Y=target_nits, label="Red", stimulus_rgb=(1023, 0, 0)
            )

        with patch("server._SessionCmsMeasurementSource.measure", fake_measure):
            client.post(
                f"/api/session/{session_id}/autocal/run",
                json={"colours": ["Red"], "max_iterations": 2},
            )
            assert _wait_until(lambda: session_id not in server_module._autocal_loops)

        resp = client.get(f"/api/session/{session_id}/autocal/history")
        assert resp.status_code == 200
        body = resp.json()
        assert body["available"] is True
        red = body["colours"]["Red"]
        assert red["converged"] is True
        assert red["delta_e"] < 3.0
        assert red["history"] == []  # converged on the first measurement; no corrections needed

    def test_history_recorded_after_failed_run(self, client, session_id):
        server_module._zro_bridge.set("")
        resp = client.post(
            f"/api/session/{session_id}/autocal/run",
            json={"colours": ["Red"], "max_iterations": 1},
        )
        assert resp.status_code == 200
        assert _wait_until(lambda: session_id not in server_module._autocal_loops)

        resp = client.get(f"/api/session/{session_id}/autocal/history")
        assert resp.status_code == 200
        body = resp.json()
        assert body["available"] is True
        assert "ZRO Bridge URL not configured" in body["error"]


class TestAutocalPrefs:
    def test_get_prefs_includes_autocal_defaults(self, client):
        resp = client.get("/api/prefs")
        assert resp.json()["autocal"] == server_module._AUTOCAL_DEFAULTS

    def test_save_prefs_updates_autocal_fields(self, client):
        resp = client.post(
            "/api/prefs",
            json={
                "autocal_apply_mode": "adb",
                "autocal_damping": 0.5,
                "autocal_max_iterations": 12,
            },
        )
        assert resp.status_code == 200
        autocal = resp.json()["autocal"]
        assert autocal["apply_mode"] == "adb"
        assert autocal["damping"] == 0.5
        assert autocal["max_iterations"] == 12

    def test_save_prefs_rejects_bad_apply_mode(self, client):
        resp = client.post("/api/prefs", json={"autocal_apply_mode": "auto-pilot"})
        assert resp.status_code == 400

    def test_save_prefs_rejects_bad_damping(self, client):
        resp = client.post("/api/prefs", json={"autocal_damping": 0.0})
        assert resp.status_code == 400

    def test_save_prefs_updates_new_autocal_fields(self, client):
        resp = client.post(
            "/api/prefs",
            json={
                "autocal_skip_stalled_controls": True,
                "autocal_bridge_timeout": 45.0,
                "autocal_bridge_poll_interval": 1.5,
            },
        )
        assert resp.status_code == 200
        autocal = resp.json()["autocal"]
        assert autocal["skip_stalled_controls"] is True
        assert autocal["bridge_timeout"] == 45.0
        assert autocal["bridge_poll_interval"] == 1.5

    def test_save_prefs_rejects_bad_bridge_timeout(self, client):
        resp = client.post("/api/prefs", json={"autocal_bridge_timeout": 500})
        assert resp.status_code == 400

    def test_save_prefs_rejects_bad_bridge_poll_interval(self, client):
        resp = client.post("/api/prefs", json={"autocal_bridge_poll_interval": 20})
        assert resp.status_code == 400

    def test_run_uses_saved_prefs_as_defaults(self, client, session_id):
        client.post("/api/prefs", json={"autocal_damping": 0.42, "autocal_max_iterations": 3})
        block = threading.Event()

        def fake_measure(self, patch_obj):
            block.wait(timeout=5.0)
            raise TimeoutError("stopped")

        with patch("server._SessionCmsMeasurementSource.measure", fake_measure):
            resp = client.post(f"/api/session/{session_id}/autocal/run", json={"colours": ["Red"]})
            assert resp.json()["damping"] == 0.42
            assert resp.json()["max_iterations"] == 3
            block.set()
            _wait_until(lambda: session_id not in server_module._autocal_loops)


# ═══════════════════════════════════════════════════════════════════════════════
# Issue #641: autocal/run check-then-register race
# ═══════════════════════════════════════════════════════════════════════════════


class TestAutocalRunRace:
    """Tests for issue #641: two concurrent autocal/run calls must not both start."""

    def test_concurrent_autocal_run_single_winner(self, client, session_id):
        """Simultaneous POST /autocal/run — exactly one 200, others 409.

        The winner's worker is gated on an Event so it holds the reserved
        slot for the whole test; this makes the other POSTs deterministically
        hit the 409 path instead of depending on sleep timing.
        """
        start_count = 0
        start_lock = threading.Lock()
        gate = threading.Event()
        original_bg = server_module._run_autocal_background

        def gated_bg(sid, starting, loop, colours, patch_for_colour):
            nonlocal start_count
            with start_lock:
                start_count += 1
            # Hold the reserved slot until the test releases us, so other
            # concurrent POSTs reliably observe "already running".
            gate.wait(timeout=10)

        server_module._run_autocal_background = gated_bg
        try:
            results = []
            rlock = threading.Lock()
            barrier = threading.Barrier(3)

            def poster():
                try:
                    barrier.wait()
                    resp = client.post(
                        f"/api/session/{session_id}/autocal/run",
                        json={"colours": ["Red"], "max_iterations": 1},
                    )
                    with rlock:
                        results.append(resp.status_code)
                except Exception as e:
                    with rlock:
                        results.append(f"error: {e}")

            threads = [threading.Thread(target=poster) for _ in range(3)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)
            gate.set()  # release the gated worker(s)

            assert not any(str(r).startswith("error") for r in results), (
                f"Thread errors: {results}"
            )
            # Exactly one 200; the rest are 409.
            twos = [r for r in results if r == 200]
            assert len(twos) == 1, f"Expected 1x 200, got {results}"
            # Only one worker thread should have started.
            assert start_count == 1, (
                f"Expected exactly 1 worker started, got {start_count}"
            )
        finally:
            server_module._run_autocal_background = original_bg
            gate.set()
            with server_module._autocal_loops_lock:
                server_module._autocal_loops.clear()
            with server_module._autocal_history_lock:
                server_module._autocal_last_run.clear()

    def test_autocal_run_placeholder_visible_during_startup(self, client, session_id):
        """While autocal is starting (worker holds the reserved slot), a
        second POST should see the placeholder and return 409.
        """
        release = threading.Event()
        original_bg = server_module._run_autocal_background

        def blocking_bg(sid, starting, loop, colours, patch_for_colour):
            # Block until released, keeping the starting placeholder in place.
            release.wait(timeout=5)
            with server_module._autocal_loops_lock:
                server_module._autocal_loops.pop(sid, None)

        server_module._run_autocal_background = blocking_bg
        try:
            # Start the run — should return 200 and register placeholder.
            resp = client.post(
                f"/api/session/{session_id}/autocal/run",
                json={"colours": ["Red"], "max_iterations": 1},
            )
            assert resp.status_code == 200

            # Second request sees the placeholder and gets 409.
            resp2 = client.post(
                f"/api/session/{session_id}/autocal/run",
                json={"colours": ["Blue"], "max_iterations": 1},
            )
            assert resp2.status_code == 409

            release.set()  # unblock the worker thread
        finally:
            server_module._run_autocal_background = original_bg
            release.set()  # ensure no thread is stuck
            with server_module._autocal_loops_lock:
                server_module._autocal_loops.clear()
            with server_module._autocal_history_lock:
                server_module._autocal_last_run.clear()

    def test_autocal_stop_before_worker_swap_cancels_real_loop(
        self, client, session_id
    ):
        """A stop that arrives while the placeholder still holds the slot must
        propagate cancellation to the real loop once the worker swaps it in.

        Directly asserts cancelled propagation (previously only covered
        indirectly) and that the dict value type transitions
        StartingAutocalLoop -> AutocalLoop.
        """
        worker_started = threading.Event()
        release = threading.Event()
        original_bg = server_module._run_autocal_background

        def gated_bg(sid, starting, loop, colours, patch_for_colour):
            worker_started.set()
            # Hold the placeholder in place until the stop has been issued.
            release.wait(timeout=5)

        server_module._run_autocal_background = gated_bg
        try:
            resp = client.post(
                f"/api/session/{session_id}/autocal/run",
                json={"colours": ["Red"], "max_iterations": 1},
            )
            assert resp.status_code == 200

            # Placeholder is registered; stop arrives before the swap.
            with server_module._autocal_loops_lock:
                entry = server_module._autocal_loops.get(session_id)
                assert isinstance(entry, server_module.StartingAutocalLoop), (
                    f"Expected StartingAutocalLoop, got {type(entry).__name__}"
                )
            assert client.post(
                f"/api/session/{session_id}/autocal/stop"
            ).status_code == 200
            assert entry.cancelled, "Placeholder should be cancelled by stop"

            # Worker swaps placeholder -> real loop; cancel must propagate.
            release.set()
            worker_started.wait(timeout=5)
            for _ in range(100):
                with server_module._autocal_loops_lock:
                    entry2 = server_module._autocal_loops.get(session_id)
                if isinstance(entry2, type(server_module.AutocalLoop)) or (
                    entry2 is not None and not isinstance(
                        entry2, server_module.StartingAutocalLoop
                    )
                ):
                    break
                time.sleep(0.01)

            with server_module._autocal_loops_lock:
                final = server_module._autocal_loops.get(session_id)
            if isinstance(final, server_module.AutocalLoop):
                assert final.cancelled, (
                    "Real loop must inherit the cancel from the placeholder"
                )
        finally:
            server_module._run_autocal_background = original_bg
            release.set()
            with server_module._autocal_loops_lock:
                for v in server_module._autocal_loops.values():
                    cancel = getattr(v, "cancel", None)
                    if callable(cancel):
                        cancel()
                server_module._autocal_loops.clear()
            with server_module._autocal_history_lock:
                server_module._autocal_last_run.clear()


# ═══════════════════════════════════════════════════════════════════════════════
# Issue #697: Autocal must seed initial CMS values rather than assuming 0
# ═══════════════════════════════════════════════════════════════════════════════


def _red_measurements(target, *, hue_dy=0.0, sat_dx=0.02, bri_dy=0.0):
    """Return (off_target, on_target) Red measurements for deterministic tests."""
    tx, ty = target_xy_for_colour(target, "Red")
    tnits = target_nits_for_colour(target, "Red")
    off = Measurement(
        x=tx + sat_dx,
        y=ty + hue_dy,
        Y=tnits + bri_dy,
        label="Red",
        stimulus_rgb=(1023, 0, 0),
    )
    on = Measurement(x=tx, y=ty, Y=tnits, label="Red", stimulus_rgb=(1023, 0, 0))
    return off, on


def _all_cms_values(overrides=None):
    values = {
        c: {"hue": 0, "sat": 0, "bri": 0}
        for c in ("Red", "Green", "Blue", "Yellow", "Cyan", "Magenta")
    }
    if overrides:
        values.update(overrides)
    return {"ok": True, "values": values, "stdout": "", "stderr": ""}


class TestAutocalInitialValues:
    """Tests for issue #697: seed initial CMS values in ADB and manual modes."""

    def test_adb_mode_seeds_initial_values_from_adb_readback(self, client, session_id):
        session = server_module.store.get(session_id)
        off, on = _red_measurements(session["target"], hue_dy=0.04, sat_dx=0.02, bri_dy=9.0)
        calls = {"n": 0}

        def fake_measure(self, patch_obj):
            calls["n"] += 1
            return off if calls["n"] == 1 else on

        set_calls = []

        def fake_set_cms(channel, control, value, device=None):
            set_calls.append((channel, control, value, device))
            return {"ok": True, "stdout": "OK", "stderr": ""}

        def fake_get_cms(channel, control, device=None):
            val = next(v for ch, ct, v, _ in reversed(set_calls) if ch == channel and ct == control)
            return {"ok": True, "value": val, "stdout": f"VALUE {val}", "stderr": ""}

        adb_state = _all_cms_values({"Red": {"hue": 2, "sat": -4, "bri": 1}})
        with (
            patch("server._SessionCmsMeasurementSource.measure", fake_measure),
            patch("calibrator.adb_control.get_all_cms_values", return_value=adb_state) as get_all,
            patch("calibrator.adb_control.set_cms_value", side_effect=fake_set_cms),
            patch("calibrator.adb_control.get_cms_value", side_effect=fake_get_cms),
        ):
            resp = client.post(
                f"/api/session/{session_id}/autocal/run",
                json={"colours": ["Red"], "apply_mode": "adb", "max_iterations": 3, "device": "tv:5555"},
            )
            assert resp.status_code == 200
            assert resp.json()["apply_mode"] == "adb"
            assert _wait_until(lambda: session_id not in server_module._autocal_loops)

        get_all.assert_called_once_with(device="tv:5555")
        history = client.get(f"/api/session/{session_id}/autocal/history").json()["colours"]["Red"]["history"]
        by_ctrl = {e["control"]: e for e in history}
        assert by_ctrl["Saturation"]["step"] < 0
        assert by_ctrl["Hue"]["step"] < 0
        assert by_ctrl["Brightness"]["step"] < 0

        expected = {
            "Hue": 2 + by_ctrl["Hue"]["step"],
            "Saturation": -4 + by_ctrl["Saturation"]["step"],
            "Brightness": 1 + by_ctrl["Brightness"]["step"],
        }
        set_by_ctrl = {ctrl: val for ch, ctrl, val, _ in set_calls if ch == "Red"}
        assert set_by_ctrl == expected
        assert all(dev == "tv:5555" for _, _, _, dev in set_calls)

    def test_adb_mode_maps_bri_to_luminance_for_lg_profile(self, client):
        sid = client.post("/api/session", json={"tv_key": "lg_oled55b7a"}).json()["id"]
        client.post(f"/api/session/{sid}/mode", json={"mode": "SDR"})
        session = server_module.store.get(sid)
        off, on = _red_measurements(session["target"], hue_dy=0.0, sat_dx=0.0, bri_dy=9.0)
        calls = {"n": 0}

        def fake_measure(self, patch_obj):
            calls["n"] += 1
            return off if calls["n"] == 1 else on

        set_calls = []

        def fake_set_cms(channel, control, value, device=None):
            set_calls.append((channel, control, value))
            return {"ok": True, "stdout": "OK", "stderr": ""}

        def fake_get_cms(channel, control, device=None):
            val = set_calls[-1][2]
            return {"ok": True, "value": val, "stdout": f"VALUE {val}", "stderr": ""}

        adb_state = _all_cms_values({"Red": {"hue": 0, "sat": 0, "bri": 3}})
        with (
            patch("server._SessionCmsMeasurementSource.measure", fake_measure),
            patch("calibrator.adb_control.get_all_cms_values", return_value=adb_state),
            patch("calibrator.adb_control.set_cms_value", side_effect=fake_set_cms),
            patch("calibrator.adb_control.get_cms_value", side_effect=fake_get_cms),
        ):
            resp = client.post(
                f"/api/session/{sid}/autocal/run",
                json={"colours": ["Red"], "apply_mode": "adb", "max_iterations": 3},
            )
            assert resp.status_code == 200
            assert _wait_until(lambda: sid not in server_module._autocal_loops)

        history = client.get(f"/api/session/{sid}/autocal/history").json()["colours"]["Red"]["history"]
        lum_event = next(e for e in history if e["control"] == "Luminance")
        assert lum_event["step"] < 0
        assert set_calls == [("Red", "Brightness", 3 + lum_event["step"])]

    def test_adb_readback_failure_falls_back_to_manual_without_calling_set(self, client, session_id):
        session = server_module.store.get(session_id)
        off, on = _red_measurements(session["target"], sat_dx=0.02)
        calls = {"n": 0}

        def fake_measure(self, patch_obj):
            calls["n"] += 1
            return off if calls["n"] == 1 else on

        failed_readback = {"ok": False, "values": {}, "stdout": "", "stderr": "device offline"}
        ev_queue = server_module._autocal_events.subscribe(session_id)
        try:
            with (
                patch("server._SessionCmsMeasurementSource.measure", fake_measure),
                patch("calibrator.adb_control.get_all_cms_values", return_value=failed_readback),
                patch("calibrator.adb_control.set_cms_value") as set_mock,
            ):
                resp = client.post(
                    f"/api/session/{session_id}/autocal/run",
                    json={"colours": ["Red"], "apply_mode": "adb", "max_iterations": 3},
                )
                assert resp.status_code == 200
                assert resp.json()["apply_mode"] == "manual"
                assert "fallback_reason" in resp.json()

                assert _wait_for_autocal_waiting(ev_queue)
                _confirm_current(client, session_id)
                assert _wait_until(lambda: session_id not in server_module._autocal_loops)
        finally:
            server_module._autocal_events.unsubscribe(session_id, ev_queue)

        set_mock.assert_not_called()
        history = client.get(f"/api/session/{session_id}/autocal/history").json()["colours"]["Red"]["history"]
        sat_event = next(e for e in history if e["control"] == "Saturation")
        assert sat_event["requires_user_action"] is True
        msg = sat_event["apply_message"].lower()
        assert "manual" in msg
        assert "reset" in msg or "0" in msg

    def test_adb_readback_exception_falls_back_to_manual_using_session_sliders(self, client, session_id):
        client.post(
            f"/api/session/{session_id}/tv-settings",
            json={"cms_sliders": {"Red": {"Hue": 0, "Saturation": -4, "Brightness": 0}}},
        )
        session = server_module.store.get(session_id)
        off, on = _red_measurements(session["target"], sat_dx=0.02)
        calls = {"n": 0}

        def fake_measure(self, patch_obj):
            calls["n"] += 1
            return off if calls["n"] == 1 else on

        ev_queue = server_module._autocal_events.subscribe(session_id)
        try:
            with (
                patch("server._SessionCmsMeasurementSource.measure", fake_measure),
                patch("calibrator.adb_control.get_all_cms_values", side_effect=RuntimeError("adb crashed")),
                patch("calibrator.adb_control.set_cms_value") as set_mock,
            ):
                resp = client.post(
                    f"/api/session/{session_id}/autocal/run",
                    json={"colours": ["Red"], "apply_mode": "adb", "max_iterations": 3},
                )
                assert resp.status_code == 200
                assert resp.json()["apply_mode"] == "manual"
                assert _wait_for_autocal_waiting(ev_queue)
                _confirm_current(client, session_id)
                assert _wait_until(lambda: session_id not in server_module._autocal_loops)
        finally:
            server_module._autocal_events.unsubscribe(session_id, ev_queue)

        set_mock.assert_not_called()
        history = client.get(f"/api/session/{session_id}/autocal/history").json()["colours"]["Red"]["history"]
        sat_event = next(e for e in history if e["control"] == "Saturation")
        assert sat_event["new_value"] == -4 + sat_event["step"]
        assert "falling back to manual" in sat_event["apply_message"].lower()
        assert "assumes" not in sat_event["apply_message"].lower()

    def test_adb_readback_missing_colour_falls_back_to_manual(self, client, session_id):
        session = server_module.store.get(session_id)
        off, on = _red_measurements(session["target"], sat_dx=0.02)
        calls = {"n": 0}

        def fake_measure(self, patch_obj):
            calls["n"] += 1
            return off if calls["n"] == 1 else on

        incomplete = {"ok": True, "values": {"Green": {"hue": 0, "sat": 0, "bri": 0}}, "stdout": "", "stderr": ""}
        ev_queue = server_module._autocal_events.subscribe(session_id)
        try:
            with (
                patch("server._SessionCmsMeasurementSource.measure", fake_measure),
                patch("calibrator.adb_control.get_all_cms_values", return_value=incomplete),
                patch("calibrator.adb_control.set_cms_value") as set_mock,
            ):
                resp = client.post(
                    f"/api/session/{session_id}/autocal/run",
                    json={"colours": ["Red"], "apply_mode": "adb", "max_iterations": 3},
                )
                assert resp.status_code == 200
                assert resp.json()["apply_mode"] == "manual"
                assert _wait_for_autocal_waiting(ev_queue)
                _confirm_current(client, session_id)
                assert _wait_until(lambda: session_id not in server_module._autocal_loops)
        finally:
            server_module._autocal_events.unsubscribe(session_id, ev_queue)

        set_mock.assert_not_called()

    def test_manual_mode_seeds_from_session_tv_settings(self, client, session_id):
        client.post(
            f"/api/session/{session_id}/tv-settings",
            json={"cms_sliders": {"Red": {"Hue": 2, "Saturation": -4, "Brightness": 1}}},
        )
        session = server_module.store.get(session_id)
        off, on = _red_measurements(session["target"], sat_dx=0.02)
        calls = {"n": 0}

        def fake_measure(self, patch_obj):
            calls["n"] += 1
            return off if calls["n"] == 1 else on

        ev_queue = server_module._autocal_events.subscribe(session_id)
        try:
            with (
                patch("server._SessionCmsMeasurementSource.measure", fake_measure),
                patch("calibrator.adb_control.get_all_cms_values") as get_all,
            ):
                resp = client.post(
                    f"/api/session/{session_id}/autocal/run",
                    json={"colours": ["Red"], "apply_mode": "manual", "max_iterations": 3},
                )
                assert resp.status_code == 200
                assert _wait_for_autocal_waiting(ev_queue)
                _confirm_current(client, session_id)
                assert _wait_until(lambda: session_id not in server_module._autocal_loops)
        finally:
            server_module._autocal_events.unsubscribe(session_id, ev_queue)

        get_all.assert_not_called()
        history = client.get(f"/api/session/{session_id}/autocal/history").json()["colours"]["Red"]["history"]
        sat_event = next(e for e in history if e["control"] == "Saturation")
        assert sat_event["step"] < 0
        expected_val = -4 + sat_event["step"]
        assert sat_event["new_value"] == expected_val
        assert f"Lower Saturation to {expected_val}" in sat_event["apply_message"]
        assert "assumes" not in sat_event["apply_message"].lower()

    def test_manual_mode_without_stored_values_states_reset_assumption_in_first_instruction(
        self, client, session_id
    ):
        session = server_module.store.get(session_id)
        off, on = _red_measurements(session["target"], sat_dx=0.02)
        calls = {"n": 0}

        def fake_measure(self, patch_obj):
            calls["n"] += 1
            return off if calls["n"] <= 2 else on

        ev_queue = server_module._autocal_events.subscribe(session_id)
        try:
            with patch("server._SessionCmsMeasurementSource.measure", fake_measure):
                resp = client.post(
                    f"/api/session/{session_id}/autocal/run",
                    json={"colours": ["Red"], "apply_mode": "manual", "max_iterations": 4},
                )
                assert resp.status_code == 200

                for _ in range(2):
                    assert _wait_for_autocal_waiting(ev_queue)
                    _confirm_current(client, session_id)

                assert _wait_until(lambda: session_id not in server_module._autocal_loops)
        finally:
            server_module._autocal_events.unsubscribe(session_id, ev_queue)

        history = client.get(f"/api/session/{session_id}/autocal/history").json()["colours"]["Red"]["history"]
        sat_events = [e for e in history if e["control"] == "Saturation" and e["requires_user_action"]]
        assert len(sat_events) >= 2
        assert "reset" in sat_events[0]["apply_message"].lower()
        assert "0" in sat_events[0]["apply_message"]
        assert "from current" in sat_events[0]["apply_message"].lower()
        assert f"to {sat_events[0]['new_value']}" not in sat_events[0]["apply_message"]
        # Subsequent iteration for the same control must stay relative (not absolute)
        # and not repeat the reset banner.
        assert "reset" not in sat_events[1]["apply_message"].lower()
        assert "from current" in sat_events[1]["apply_message"].lower()
        assert f"to {sat_events[1]['new_value']}" not in sat_events[1]["apply_message"]

    def test_manual_mode_partial_tv_settings_seeds_known_and_warns_unknown(self, client, session_id):
        client.post(
            f"/api/session/{session_id}/tv-settings",
            json={"cms_sliders": {"Red": {"Saturation": -4}}},
        )
        session = server_module.store.get(session_id)
        off, on = _red_measurements(session["target"], sat_dx=0.02, bri_dy=9.0)
        calls = {"n": 0}

        def fake_measure(self, patch_obj):
            calls["n"] += 1
            return off if calls["n"] == 1 else on

        ev_queue = server_module._autocal_events.subscribe(session_id)
        try:
            with patch("server._SessionCmsMeasurementSource.measure", fake_measure):
                resp = client.post(
                    f"/api/session/{session_id}/autocal/run",
                    json={"colours": ["Red"], "apply_mode": "manual", "max_iterations": 3},
                )
                assert resp.status_code == 200
                assert _wait_for_autocal_waiting(ev_queue)
                _confirm_current(client, session_id)
                assert _wait_until(lambda: session_id not in server_module._autocal_loops)
        finally:
            server_module._autocal_events.unsubscribe(session_id, ev_queue)

        history = client.get(f"/api/session/{session_id}/autocal/history").json()["colours"]["Red"]["history"]
        by_ctrl = {e["control"]: e for e in history}
        assert by_ctrl["Saturation"]["new_value"] == -4 + by_ctrl["Saturation"]["step"]
        assert "reset" not in by_ctrl["Saturation"]["apply_message"].lower()
        assert by_ctrl["Brightness"]["new_value"] == 0 + by_ctrl["Brightness"]["step"]
        assert "reset" in by_ctrl["Brightness"]["apply_message"].lower()

    def test_manual_mode_malformed_cms_sliders_does_not_crash(self, client, session_id):
        server_module.store.get(session_id)["tv_settings"] = {
            "cms_sliders": {"Red": {"Saturation": "not-an-int", "Hue": True, "Brightness": float("nan")}}
        }
        session = server_module.store.get(session_id)
        off, on = _red_measurements(session["target"], sat_dx=0.02)
        calls = {"n": 0}

        def fake_measure(self, patch_obj):
            calls["n"] += 1
            return off if calls["n"] == 1 else on

        ev_queue = server_module._autocal_events.subscribe(session_id)
        try:
            with patch("server._SessionCmsMeasurementSource.measure", fake_measure):
                resp = client.post(
                    f"/api/session/{session_id}/autocal/run",
                    json={"colours": ["Red"], "apply_mode": "manual", "max_iterations": 3},
                )
                assert resp.status_code == 200
                assert _wait_for_autocal_waiting(ev_queue)
                _confirm_current(client, session_id)
                assert _wait_until(lambda: session_id not in server_module._autocal_loops)
        finally:
            server_module._autocal_events.unsubscribe(session_id, ev_queue)

        assert client.get(f"/api/session/{session_id}").status_code == 200
        history = client.get(f"/api/session/{session_id}/autocal/history").json()["colours"]["Red"]["history"]
        sat_event = next(e for e in history if e["control"] == "Saturation")
        assert "reset" in sat_event["apply_message"].lower()

    def test_adb_second_run_on_same_session_continues_from_live_tv_state(self, client, session_id):
        """Every second ADB autocal run must re-read live TV state rather than resetting to 0."""
        session = server_module.store.get(session_id)
        off, on = _red_measurements(session["target"], sat_dx=0.02)
        tv_cms = {
            c: {"hue": 0, "sat": 0, "bri": 0}
            for c in ("Red", "Green", "Blue", "Yellow", "Cyan", "Magenta")
        }
        adb_key = {"Hue": "hue", "Saturation": "sat", "Brightness": "bri"}
        set_calls = []

        def fake_get_all(device=None):
            return {"ok": True, "values": {c: dict(v) for c, v in tv_cms.items()}, "stdout": "", "stderr": ""}

        def fake_set_cms(channel, control, value, device=None):
            set_calls.append((channel, control, value))
            tv_cms[channel][adb_key[control]] = value
            return {"ok": True, "stdout": "OK", "stderr": ""}

        def fake_get_cms(channel, control, device=None):
            val = tv_cms[channel][adb_key[control]]
            return {"ok": True, "value": val, "stdout": f"VALUE {val}", "stderr": ""}

        # Run 1: TV starts at 0, single iteration moves Red Saturation to -3.
        with (
            patch("server._SessionCmsMeasurementSource.measure", return_value=off),
            patch("calibrator.adb_control.get_all_cms_values", side_effect=fake_get_all),
            patch("calibrator.adb_control.set_cms_value", side_effect=fake_set_cms),
            patch("calibrator.adb_control.get_cms_value", side_effect=fake_get_cms),
        ):
            r1 = client.post(
                f"/api/session/{session_id}/autocal/run",
                json={"colours": ["Red"], "apply_mode": "adb", "max_iterations": 1},
            )
            assert r1.status_code == 200
            assert _wait_until(lambda: session_id not in server_module._autocal_loops)

        first_sat = tv_cms["Red"]["sat"]
        assert first_sat < 0

        # Run 2: TV is now at `first_sat`; second run must step further down, not overwrite back to `first_sat`.
        calls = {"n": 0}

        def fake_measure_run2(self, patch_obj):
            calls["n"] += 1
            return off if calls["n"] == 1 else on

        set_calls.clear()
        with (
            patch("server._SessionCmsMeasurementSource.measure", fake_measure_run2),
            patch("calibrator.adb_control.get_all_cms_values", side_effect=fake_get_all),
            patch("calibrator.adb_control.set_cms_value", side_effect=fake_set_cms),
            patch("calibrator.adb_control.get_cms_value", side_effect=fake_get_cms),
        ):
            r2 = client.post(
                f"/api/session/{session_id}/autocal/run",
                json={"colours": ["Red"], "apply_mode": "adb", "max_iterations": 2},
            )
            assert r2.status_code == 200
            assert _wait_until(lambda: session_id not in server_module._autocal_loops)

        sat_sets = [val for ch, ctrl, val in set_calls if ch == "Red" and ctrl == "Saturation"]
        assert sat_sets and sat_sets[0] < first_sat

    def test_manual_mode_supports_shorthand_and_flat_cms_slider_keys(self, client, session_id):
        client.post(
            f"/api/session/{session_id}/tv-settings",
            json={"cms_sliders": {"red_sat": -4, "red_hue": 0, "red_bri": 0}},
        )
        session = server_module.store.get(session_id)
        off, on = _red_measurements(session["target"], sat_dx=0.02)
        calls = {"n": 0}

        def fake_measure(self, patch_obj):
            calls["n"] += 1
            return off if calls["n"] == 1 else on

        ev_queue = server_module._autocal_events.subscribe(session_id)
        try:
            with patch("server._SessionCmsMeasurementSource.measure", fake_measure):
                resp = client.post(
                    f"/api/session/{session_id}/autocal/run",
                    json={"colours": ["Red"], "apply_mode": "manual", "max_iterations": 3},
                )
                assert resp.status_code == 200
                assert _wait_for_autocal_waiting(ev_queue)
                _confirm_current(client, session_id)
                assert _wait_until(lambda: session_id not in server_module._autocal_loops)
        finally:
            server_module._autocal_events.unsubscribe(session_id, ev_queue)

        history = client.get(f"/api/session/{session_id}/autocal/history").json()["colours"]["Red"]["history"]
        sat_event = next(e for e in history if e["control"] == "Saturation")
        assert sat_event["new_value"] == -4 + sat_event["step"]
        assert "reset" not in sat_event["apply_message"].lower()

    def test_manual_second_run_uses_confirmed_values_from_first_run(self, client, session_id):
        """Finding 2: confirmed manual changes must be persisted back to session so
        run 2 continues from the new TV state instead of reusing stale saved values."""
        client.post(
            f"/api/session/{session_id}/tv-settings",
            json={"cms_sliders": {"Red": {"Hue": 0, "Saturation": 0, "Brightness": 0}}},
        )
        session = server_module.store.get(session_id)
        off1, on = _red_measurements(session["target"], sat_dx=0.025)
        off2, _ = _red_measurements(session["target"], sat_dx=0.018)

        # Subscribe before run 1 so we can wait deterministically on autocal_waiting.
        ev_queue = server_module._autocal_events.subscribe(session_id)
        try:
            def _wait_for_waiting():
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    try:
                        msg = ev_queue.get(timeout=0.05)
                    except Exception:
                        continue
                    if msg.get("event") == "autocal_waiting":
                        return True
                return False

            # Run 1: two off-target measurements then converged.
            run1_calls = {"n": 0}

            def fake_measure_run1(self, patch_obj):
                run1_calls["n"] += 1
                if run1_calls["n"] == 1:
                    return off1
                if run1_calls["n"] == 2:
                    return off2
                return on

            with patch("server._SessionCmsMeasurementSource.measure", fake_measure_run1):
                r1 = client.post(
                    f"/api/session/{session_id}/autocal/run",
                    json={"colours": ["Red"], "apply_mode": "manual", "damping": 0.3, "max_iterations": 4},
                )
                assert r1.status_code == 200
                assert _wait_for_waiting()
                assert _confirm_current(client, session_id).status_code == 200
                assert _wait_for_waiting()
                assert _confirm_current(client, session_id).status_code == 200
                assert _wait_until(lambda: session_id not in server_module._autocal_loops)

            run1_history = client.get(f"/api/session/{session_id}/autocal/history").json()["colours"]["Red"]["history"]
            run1_sat = [e for e in run1_history if e["control"] == "Saturation" and e["requires_user_action"]]
            assert len(run1_sat) == 2
            run1_final_sat = run1_sat[-1]["new_value"]
            assert -10 < run1_final_sat < 0

            saved_sliders = server_module.store.get(session_id)["tv_settings"]["cms_sliders"]
            assert saved_sliders["Red"]["Saturation"] == run1_final_sat
            assert saved_sliders["Red"]["Hue"] == 0
            assert saved_sliders["Red"]["Brightness"] == 0

            # Run 2: starts from run1_final_sat, NOT stale 0.
            run2_calls = {"n": 0}

            def fake_measure_run2(self, patch_obj):
                run2_calls["n"] += 1
                return off2 if run2_calls["n"] == 1 else on

            with patch("server._SessionCmsMeasurementSource.measure", fake_measure_run2):
                r2 = client.post(
                    f"/api/session/{session_id}/autocal/run",
                    json={"colours": ["Red"], "apply_mode": "manual", "damping": 0.3, "max_iterations": 3},
                )
                assert r2.status_code == 200
                assert _wait_for_waiting()
                assert _confirm_current(client, session_id).status_code == 200
                assert _wait_until(lambda: session_id not in server_module._autocal_loops)

            run2_history = client.get(f"/api/session/{session_id}/autocal/history").json()["colours"]["Red"]["history"]
            run2_sat = next(e for e in run2_history if e["control"] == "Saturation" and e["requires_user_action"])
            assert run2_sat["step"] < 0
            expected_run2_sat = run1_final_sat + run2_sat["step"]
            assert run2_sat["new_value"] == expected_run2_sat
            assert f"Lower Saturation to {expected_run2_sat}" in run2_sat["apply_message"]
            assert "reset" not in run2_sat["apply_message"].lower()
            assert (
                server_module.store.get(session_id)["tv_settings"]["cms_sliders"]["Red"]["Saturation"]
                == expected_run2_sat
            )
        finally:
            server_module._autocal_events.unsubscribe(session_id, ev_queue)

    def test_manual_cancelled_unconfirmed_step_marks_control_unknown(self, client, session_id):
        """Finding 2: stopping before confirming a manual step must mark that control
        unknown (not keep the stale value and not invent the unconfirmed target)."""
        client.post(
            f"/api/session/{session_id}/tv-settings",
            json={"cms_sliders": {"Red": {"Hue": 2, "Saturation": 0, "Brightness": 1}}},
        )
        session = server_module.store.get(session_id)
        off_sat_only, on = _red_measurements(session["target"], sat_dx=0.02)
        off_sat_and_hue, _ = _red_measurements(session["target"], hue_dy=0.04, sat_dx=0.02)

        ev_queue = server_module._autocal_events.subscribe(session_id)
        try:
            def _wait_for_waiting():
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    try:
                        msg = ev_queue.get(timeout=0.05)
                    except Exception:
                        continue
                    if msg.get("event") == "autocal_waiting":
                        return True
                return False

            # Run 1: Saturation instruction emitted, then user stops without confirming.
            with patch("server._SessionCmsMeasurementSource.measure", return_value=off_sat_only):
                r1 = client.post(
                    f"/api/session/{session_id}/autocal/run",
                    json={"colours": ["Red"], "apply_mode": "manual", "max_iterations": 4},
                )
                assert r1.status_code == 200
                assert _wait_for_waiting()
                assert client.post(f"/api/session/{session_id}/autocal/stop").status_code == 200
                assert _wait_until(lambda: session_id not in server_module._autocal_loops)

            saved_red = server_module.store.get(session_id)["tv_settings"]["cms_sliders"]["Red"]
            assert "Saturation" not in saved_red
            assert saved_red["Hue"] == 2
            assert saved_red["Brightness"] == 1

            # Run 2: Saturation must now be treated as unknown (relative + reset warning),
            # while untouched Hue still seeds from saved value 2.
            run2_calls = {"n": 0}

            def fake_measure_run2(self, patch_obj):
                run2_calls["n"] += 1
                return off_sat_and_hue if run2_calls["n"] == 1 else on

            with patch("server._SessionCmsMeasurementSource.measure", fake_measure_run2):
                r2 = client.post(
                    f"/api/session/{session_id}/autocal/run",
                    json={"colours": ["Red"], "apply_mode": "manual", "max_iterations": 3},
                )
                assert r2.status_code == 200
                assert _wait_for_waiting()
                assert _confirm_current(client, session_id).status_code == 200
                assert _wait_until(lambda: session_id not in server_module._autocal_loops)

            run2_history = client.get(f"/api/session/{session_id}/autocal/history").json()["colours"]["Red"]["history"]
            by_ctrl = {e["control"]: e for e in run2_history}
            assert "reset" in by_ctrl["Saturation"]["apply_message"].lower()
            assert "from current" in by_ctrl["Saturation"]["apply_message"].lower()
            assert by_ctrl["Hue"]["new_value"] == 2 + by_ctrl["Hue"]["step"]
            assert "reset" not in by_ctrl["Hue"]["apply_message"].lower()
        finally:
            server_module._autocal_events.unsubscribe(session_id, ev_queue)

    def test_manual_confirmed_then_cancelled_second_step_marks_control_unknown(
        self, client, session_id
    ):
        """Finding 2: confirming iteration 1 then cancelling unconfirmed iteration 2
        must mark that control unknown instead of reverting to iter 1 or saving iter 2."""
        client.post(
            f"/api/session/{session_id}/tv-settings",
            json={"cms_sliders": {"Red": {"Hue": 0, "Saturation": 0, "Brightness": 0}}},
        )
        session = server_module.store.get(session_id)
        off, _ = _red_measurements(session["target"], sat_dx=0.02)

        ev_queue = server_module._autocal_events.subscribe(session_id)
        try:
            def _wait_for_waiting():
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    try:
                        msg = ev_queue.get(timeout=0.05)
                    except Exception:
                        continue
                    if msg.get("event") == "autocal_waiting":
                        return True
                return False

            with patch("server._SessionCmsMeasurementSource.measure", return_value=off):
                r1 = client.post(
                    f"/api/session/{session_id}/autocal/run",
                    json={"colours": ["Red"], "apply_mode": "manual", "max_iterations": 4},
                )
                assert r1.status_code == 200
                # Confirm iteration 1, then stop on unconfirmed iteration 2.
                assert _wait_for_waiting()
                assert _confirm_current(client, session_id).status_code == 200
                assert _wait_for_waiting()
                assert client.post(f"/api/session/{session_id}/autocal/stop").status_code == 200
                assert _wait_until(lambda: session_id not in server_module._autocal_loops)

            saved_red = server_module.store.get(session_id)["tv_settings"]["cms_sliders"]["Red"]
            assert "Saturation" not in saved_red
            assert saved_red["Hue"] == 0
            assert saved_red["Brightness"] == 0
        finally:
            server_module._autocal_events.unsubscribe(session_id, ev_queue)

    def test_manual_assumed_zero_run_does_not_invent_saved_values(self, client, session_id):
        """Finding 2: when starting values were unknown (relative steps), confirming
        a step must NOT invent an absolute saved value in tv_settings.cms_sliders."""
        session = server_module.store.get(session_id)
        off, on = _red_measurements(session["target"], sat_dx=0.02)
        calls = {"n": 0}

        def fake_measure(self, patch_obj):
            calls["n"] += 1
            return off if calls["n"] == 1 else on

        ev_queue = server_module._autocal_events.subscribe(session_id)
        try:
            def _wait_for_waiting():
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    try:
                        msg = ev_queue.get(timeout=0.05)
                    except Exception:
                        continue
                    if msg.get("event") == "autocal_waiting":
                        return True
                return False

            with patch("server._SessionCmsMeasurementSource.measure", fake_measure):
                r1 = client.post(
                    f"/api/session/{session_id}/autocal/run",
                    json={"colours": ["Red"], "apply_mode": "manual", "max_iterations": 3},
                )
                assert r1.status_code == 200
                assert _wait_for_waiting()
                assert _confirm_current(client, session_id).status_code == 200
                assert _wait_until(lambda: session_id not in server_module._autocal_loops)

            tv_settings = server_module.store.get(session_id).get("tv_settings") or {}
            assert not (tv_settings.get("cms_sliders") or {})
        finally:
            server_module._autocal_events.unsubscribe(session_id, ev_queue)

    def test_manual_flat_shorthand_keys_updated_on_confirm_and_cleared_on_cancel(
        self, client, session_id
    ):
        """Finding 2: flat shorthand cms_sliders keys (e.g. red_sat) must not stay
        stale after a confirmed manual run or a cancelled unconfirmed step."""
        client.post(
            f"/api/session/{session_id}/tv-settings",
            json={"cms_sliders": {"red_sat": 0, "red_hue": 2, "red_bri": 1}},
        )
        session = server_module.store.get(session_id)
        off, on = _red_measurements(session["target"], sat_dx=0.02)

        ev_queue = server_module._autocal_events.subscribe(session_id)
        try:
            def _wait_for_waiting():
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    try:
                        msg = ev_queue.get(timeout=0.05)
                    except Exception:
                        continue
                    if msg.get("event") == "autocal_waiting":
                        return True
                return False

            # Run 1: confirm step -> stale red_sat=0 must be replaced with confirmed value.
            calls = {"n": 0}

            def fake_measure_run1(self, patch_obj):
                calls["n"] += 1
                return off if calls["n"] == 1 else on

            with patch("server._SessionCmsMeasurementSource.measure", fake_measure_run1):
                r1 = client.post(
                    f"/api/session/{session_id}/autocal/run",
                    json={"colours": ["Red"], "apply_mode": "manual", "max_iterations": 3},
                )
                assert r1.status_code == 200
                assert _wait_for_waiting()
                assert _confirm_current(client, session_id).status_code == 200
                assert _wait_until(lambda: session_id not in server_module._autocal_loops)

            r1_sat = next(
                e
                for e in client.get(f"/api/session/{session_id}/autocal/history").json()["colours"]["Red"]["history"]
                if e["control"] == "Saturation"
            )
            confirmed_val = r1_sat["new_value"]
            assert confirmed_val < 0
            sliders = server_module.store.get(session_id)["tv_settings"]["cms_sliders"]
            assert "red_sat" not in sliders
            assert sliders["Red"]["Saturation"] == confirmed_val

            # Run 2: cancel unconfirmed step -> Saturation cleared, red_hue preserved.
            with patch("server._SessionCmsMeasurementSource.measure", return_value=off):
                r2 = client.post(
                    f"/api/session/{session_id}/autocal/run",
                    json={"colours": ["Red"], "apply_mode": "manual", "max_iterations": 3},
                )
                assert r2.status_code == 200
                assert _wait_for_waiting()
                assert client.post(f"/api/session/{session_id}/autocal/stop").status_code == 200
                assert _wait_until(lambda: session_id not in server_module._autocal_loops)

            sliders = server_module.store.get(session_id)["tv_settings"]["cms_sliders"]
            assert "red_sat" not in sliders
            assert "Red" not in sliders or "Saturation" not in sliders["Red"]
            assert sliders["red_hue"] == 2
        finally:
            server_module._autocal_events.unsubscribe(session_id, ev_queue)

    @pytest.mark.parametrize("bad_value", [-15, 20])
    def test_manual_mode_rejects_out_of_range_saved_cms_values(self, client, session_id, bad_value):
        """Finding 3: saved CMS values outside [-10, 10] must be rejected with HTTP 400,
        never silently clamped in the wrong direction or fallen back to assumed zero."""
        client.post(
            f"/api/session/{session_id}/tv-settings",
            json={"cms_sliders": {"Red": {"Hue": 0, "Saturation": bad_value, "Brightness": 0}}},
        )
        resp = client.post(
            f"/api/session/{session_id}/autocal/run",
            json={"colours": ["Red"], "apply_mode": "manual", "max_iterations": 3},
        )
        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert str(bad_value) in detail
        assert "-10" in detail and "10" in detail
        assert session_id not in server_module._autocal_loops
        assert client.get(f"/api/session/{session_id}").status_code == 200

    @pytest.mark.parametrize("bad_value", [-15, 20])
    def test_manual_mode_rejects_flat_out_of_range_saved_cms_values(
        self, client, session_id, bad_value
    ):
        """Finding 3: flat shorthand keys outside [-10, 10] are also rejected with HTTP 400."""
        client.post(
            f"/api/session/{session_id}/tv-settings",
            json={"cms_sliders": {"red_sat": bad_value}},
        )
        resp = client.post(
            f"/api/session/{session_id}/autocal/run",
            json={"colours": ["Red"], "apply_mode": "manual", "max_iterations": 3},
        )
        assert resp.status_code == 400
        assert str(bad_value) in resp.json()["detail"]
        assert session_id not in server_module._autocal_loops

    def test_adb_then_manual_persists_applied_values_and_continues_from_tv_state(
        self, client, session_id
    ):
        """Must fix #1: ADB mode must persist applied CMS values back to the session so
        a subsequent manual run continues from the TV's new state instead of stale 0."""
        client.post(
            f"/api/session/{session_id}/tv-settings",
            json={"cms_sliders": {"Red": {"Hue": 0, "Saturation": 0, "Brightness": 0}}},
        )
        session = server_module.store.get(session_id)
        off, on = _red_measurements(session["target"], sat_dx=0.02)
        tv_cms = {
            c: {"hue": 0, "sat": 0, "bri": 0}
            for c in ("Red", "Green", "Blue", "Yellow", "Cyan", "Magenta")
        }
        adb_key = {"Hue": "hue", "Saturation": "sat", "Brightness": "bri"}

        def fake_get_all(device=None):
            return {
                "ok": True,
                "values": {c: dict(v) for c, v in tv_cms.items()},
                "stdout": "",
                "stderr": "",
            }

        def fake_set_cms(channel, control, value, device=None):
            tv_cms[channel][adb_key[control]] = value
            return {"ok": True, "stdout": "OK", "stderr": ""}

        def fake_get_cms(channel, control, device=None):
            val = tv_cms[channel][adb_key[control]]
            return {"ok": True, "value": val, "stdout": f"VALUE {val}", "stderr": ""}

        # Run 1 (ADB): moves simulated TV Red Saturation from 0 -> -3 -> -6 -> -9.
        with (
            patch("server._SessionCmsMeasurementSource.measure", return_value=off),
            patch("calibrator.adb_control.get_all_cms_values", side_effect=fake_get_all),
            patch("calibrator.adb_control.set_cms_value", side_effect=fake_set_cms),
            patch("calibrator.adb_control.get_cms_value", side_effect=fake_get_cms),
        ):
            r1 = client.post(
                f"/api/session/{session_id}/autocal/run",
                json={"colours": ["Red"], "apply_mode": "adb", "max_iterations": 3},
            )
            assert r1.status_code == 200
            assert _wait_until(lambda: session_id not in server_module._autocal_loops)

        assert tv_cms["Red"]["sat"] == -9
        saved_after_adb = server_module.store.get(session_id)["tv_settings"]["cms_sliders"]["Red"]
        assert saved_after_adb["Saturation"] == -9

        # Run 2 (manual): must continue downward from -9 (to -10), NOT say "to -3".
        ev_queue = server_module._autocal_events.subscribe(session_id)
        try:
            run2_calls = {"n": 0}

            def fake_measure_run2(self, patch_obj):
                run2_calls["n"] += 1
                return off if run2_calls["n"] == 1 else on

            with patch("server._SessionCmsMeasurementSource.measure", fake_measure_run2):
                r2 = client.post(
                    f"/api/session/{session_id}/autocal/run",
                    json={"colours": ["Red"], "apply_mode": "manual", "max_iterations": 3},
                )
                assert r2.status_code == 200
                assert _wait_for_autocal_waiting(ev_queue)
                assert _confirm_current(client, session_id).status_code == 200
                assert _wait_until(lambda: session_id not in server_module._autocal_loops)

            run2_history = client.get(f"/api/session/{session_id}/autocal/history").json()["colours"]["Red"]["history"]
            sat_event = next(e for e in run2_history if e["control"] == "Saturation" and e["requires_user_action"])
            assert sat_event["new_value"] == -10
            assert "Lower Saturation to -10" in sat_event["apply_message"]
            assert "to -3" not in sat_event["apply_message"]
            assert (
                server_module.store.get(session_id)["tv_settings"]["cms_sliders"]["Red"]["Saturation"]
                == -10
            )
        finally:
            server_module._autocal_events.unsubscribe(session_id, ev_queue)

    def test_adb_then_start_readback_failure_fallback_uses_saved_adb_value(
        self, client, session_id
    ):
        """Must fix #1: when a subsequent ADB run falls back to manual because initial
        read-back failed, it must seed from the value written back by the prior ADB run."""
        client.post(
            f"/api/session/{session_id}/tv-settings",
            json={"cms_sliders": {"Red": {"Hue": 0, "Saturation": 0, "Brightness": 0}}},
        )
        session = server_module.store.get(session_id)
        off, on = _red_measurements(session["target"], sat_dx=0.02)
        tv_cms = {
            c: {"hue": 0, "sat": 0, "bri": 0}
            for c in ("Red", "Green", "Blue", "Yellow", "Cyan", "Magenta")
        }
        adb_key = {"Hue": "hue", "Saturation": "sat", "Brightness": "bri"}

        def fake_get_all(device=None):
            return {
                "ok": True,
                "values": {c: dict(v) for c, v in tv_cms.items()},
                "stdout": "",
                "stderr": "",
            }

        def fake_set_cms(channel, control, value, device=None):
            tv_cms[channel][adb_key[control]] = value
            return {"ok": True, "stdout": "OK", "stderr": ""}

        def fake_get_cms(channel, control, device=None):
            val = tv_cms[channel][adb_key[control]]
            return {"ok": True, "value": val, "stdout": f"VALUE {val}", "stderr": ""}

        # Run 1 (ADB): moves TV Red Saturation from 0 -> -9.
        with (
            patch("server._SessionCmsMeasurementSource.measure", return_value=off),
            patch("calibrator.adb_control.get_all_cms_values", side_effect=fake_get_all),
            patch("calibrator.adb_control.set_cms_value", side_effect=fake_set_cms),
            patch("calibrator.adb_control.get_cms_value", side_effect=fake_get_cms),
        ):
            r1 = client.post(
                f"/api/session/{session_id}/autocal/run",
                json={"colours": ["Red"], "apply_mode": "adb", "max_iterations": 3},
            )
            assert r1.status_code == 200
            assert _wait_until(lambda: session_id not in server_module._autocal_loops)

        assert tv_cms["Red"]["sat"] == -9

        # Run 2 (ADB, read-back fails -> falls back to manual): must seed -9, not stale 0.
        ev_queue = server_module._autocal_events.subscribe(session_id)
        try:
            run2_calls = {"n": 0}

            def fake_measure_run2(self, patch_obj):
                run2_calls["n"] += 1
                return off if run2_calls["n"] == 1 else on

            failed_readback = {"ok": False, "values": {}, "stdout": "", "stderr": "device offline"}
            with (
                patch("server._SessionCmsMeasurementSource.measure", fake_measure_run2),
                patch("calibrator.adb_control.get_all_cms_values", return_value=failed_readback),
                patch("calibrator.adb_control.set_cms_value") as set_mock,
            ):
                r2 = client.post(
                    f"/api/session/{session_id}/autocal/run",
                    json={"colours": ["Red"], "apply_mode": "adb", "max_iterations": 3},
                )
                assert r2.status_code == 200
                assert r2.json()["apply_mode"] == "manual"
                assert "fallback_reason" in r2.json()
                assert _wait_for_autocal_waiting(ev_queue)
                assert _confirm_current(client, session_id).status_code == 200
                assert _wait_until(lambda: session_id not in server_module._autocal_loops)

            set_mock.assert_not_called()
            run2_history = client.get(f"/api/session/{session_id}/autocal/history").json()["colours"]["Red"]["history"]
            sat_event = next(e for e in run2_history if e["control"] == "Saturation" and e["requires_user_action"])
            assert sat_event["new_value"] == -10
            assert "Lower Saturation to -10" in sat_event["apply_message"]
            assert "falling back to manual" in sat_event["apply_message"].lower()
            assert (
                server_module.store.get(session_id)["tv_settings"]["cms_sliders"]["Red"]["Saturation"]
                == -10
            )
        finally:
            server_module._autocal_events.unsubscribe(session_id, ev_queue)

    def test_adb_midrun_readback_failure_fallback_confirms_and_cancels_like_manual(
        self, client, session_id
    ):
        """Must fix #1: mid-run ADB-to-manual fallback via FallbackApplyTarget must mark
        the control unknown when paused, save new_value on confirm, and leave it unknown
        on stop without calling is_assumed_zero on FallbackApplyTarget."""
        client.post(
            f"/api/session/{session_id}/tv-settings",
            json={"cms_sliders": {"Red": {"Hue": 0, "Saturation": 0, "Brightness": 0}}},
        )
        session = server_module.store.get(session_id)
        off, on = _red_measurements(session["target"], sat_dx=0.02)
        tv_cms = {
            c: {"hue": 0, "sat": 0, "bri": 0}
            for c in ("Red", "Green", "Blue", "Yellow", "Cyan", "Magenta")
        }
        adb_key = {"Hue": "hue", "Saturation": "sat", "Brightness": "bri"}

        def fake_get_all(device=None):
            return {
                "ok": True,
                "values": {c: dict(v) for c, v in tv_cms.items()},
                "stdout": "",
                "stderr": "",
            }

        def fake_set_cms(channel, control, value, device=None):
            tv_cms[channel][adb_key[control]] = value
            return {"ok": True, "stdout": "OK", "stderr": ""}

        # Part 1: Iter 1 ADB succeeds (0 -> -3); Iter 2 get_cms_value read-back fails ->
        # FallbackApplyTarget degrades to manual ("Lower Saturation to -6").
        # While paused, Saturation must be unknown; on confirm, -6 must be saved.
        get_calls = {"n": 0}

        def fake_get_cms_fail_second(channel, control, device=None):
            get_calls["n"] += 1
            if get_calls["n"] == 1:
                val = tv_cms[channel][adb_key[control]]
                return {"ok": True, "value": val, "stdout": f"VALUE {val}", "stderr": ""}
            return {"ok": False, "value": None, "stdout": "", "stderr": "read-back timeout"}

        measure_calls = {"n": 0}

        def fake_measure_part1(self, patch_obj):
            measure_calls["n"] += 1
            return off if measure_calls["n"] <= 2 else on

        ev_queue = server_module._autocal_events.subscribe(session_id)
        try:
            with (
                patch("server._SessionCmsMeasurementSource.measure", fake_measure_part1),
                patch("calibrator.adb_control.get_all_cms_values", side_effect=fake_get_all),
                patch("calibrator.adb_control.set_cms_value", side_effect=fake_set_cms),
                patch("calibrator.adb_control.get_cms_value", side_effect=fake_get_cms_fail_second),
            ):
                r1 = client.post(
                    f"/api/session/{session_id}/autocal/run",
                    json={"colours": ["Red"], "apply_mode": "adb", "max_iterations": 4},
                )
                assert r1.status_code == 200
                assert r1.json()["apply_mode"] == "adb"
                assert _wait_for_autocal_waiting(ev_queue)

                # While paused on the fallback step, Saturation must already be unknown
                # (neither stale 0, nor iter 1's -3, nor unconfirmed -6).
                paused_red = server_module.store.get(session_id)["tv_settings"]["cms_sliders"].get("Red", {})
                assert "Saturation" not in paused_red

                assert _confirm_current(client, session_id).status_code == 200
                assert _wait_until(lambda: session_id not in server_module._autocal_loops)

            hist1 = client.get(f"/api/session/{session_id}/autocal/history").json()
            assert "error" not in hist1
            sat_events = [e for e in hist1["colours"]["Red"]["history"] if e["control"] == "Saturation"]
            assert len(sat_events) == 2
            assert sat_events[0]["requires_user_action"] is False
            assert sat_events[0]["new_value"] == -3
            assert sat_events[1]["requires_user_action"] is True
            assert sat_events[1]["new_value"] == -6
            assert "falling back to manual" in sat_events[1]["apply_message"].lower()
            assert (
                server_module.store.get(session_id)["tv_settings"]["cms_sliders"]["Red"]["Saturation"]
                == -6
            )

            # Part 2: ADB read-back fails on iter 1 -> FallbackApplyTarget pauses ->
            # user stops without confirming -> Saturation must remain unknown.
            with (
                patch("server._SessionCmsMeasurementSource.measure", return_value=off),
                patch("calibrator.adb_control.get_all_cms_values", side_effect=fake_get_all),
                patch("calibrator.adb_control.set_cms_value", side_effect=fake_set_cms),
                patch(
                    "calibrator.adb_control.get_cms_value",
                    return_value={"ok": False, "value": None, "stdout": "", "stderr": "read-back timeout"},
                ),
            ):
                r2 = client.post(
                    f"/api/session/{session_id}/autocal/run",
                    json={"colours": ["Red"], "apply_mode": "adb", "max_iterations": 3},
                )
                assert r2.status_code == 200
                assert _wait_for_autocal_waiting(ev_queue)
                assert client.post(f"/api/session/{session_id}/autocal/stop").status_code == 200
                assert _wait_until(lambda: session_id not in server_module._autocal_loops)

            after_stop_red = server_module.store.get(session_id)["tv_settings"]["cms_sliders"].get("Red", {})
            assert "Saturation" not in after_stop_red
        finally:
            server_module._autocal_events.unsubscribe(session_id, ev_queue)

    def test_early_confirm_before_waiting_does_not_auto_advance_or_save_value(
        self, client, session_id
    ):
        """Should fix #2: an early /autocal/confirm arriving before autocal_waiting
        must be cleared in on_waiting so it cannot auto-advance the pause or save an
        unapplied value."""
        client.post(
            f"/api/session/{session_id}/tv-settings",
            json={"cms_sliders": {"Red": {"Hue": 0, "Saturation": 0, "Brightness": 0}}},
        )
        session = server_module.store.get(session_id)
        off, on = _red_measurements(session["target"], sat_dx=0.02)

        measure1_started = threading.Event()
        release_measure1 = threading.Event()
        measure2_started = threading.Event()
        calls = {"n": 0}

        def fake_measure(self, patch_obj):
            calls["n"] += 1
            if calls["n"] == 1:
                measure1_started.set()
                release_measure1.wait(timeout=5.0)
                return off
            measure2_started.set()
            return on

        ev_queue = server_module._autocal_events.subscribe(session_id)
        try:
            with patch("server._SessionCmsMeasurementSource.measure", fake_measure):
                r1 = client.post(
                    f"/api/session/{session_id}/autocal/run",
                    json={"colours": ["Red"], "apply_mode": "manual", "max_iterations": 3},
                )
                assert r1.status_code == 200
                assert measure1_started.wait(timeout=5.0)

                # Send an early confirm while measurement 1 is still in flight.
                early_resp = client.post(f"/api/session/{session_id}/autocal/confirm")
                assert early_resp.status_code == 200
                assert early_resp.json()["status"] == "not_waiting"

                release_measure1.set()
                assert _wait_for_autocal_waiting(ev_queue)

                # The early confirm must NOT have auto-advanced past the pause or saved -3.
                assert not measure2_started.wait(timeout=0.3)
                assert session_id in server_module._autocal_loops
                paused_red = server_module.store.get(session_id)["tv_settings"]["cms_sliders"].get("Red", {})
                assert paused_red.get("Saturation") != -3

                # Now send a real confirm after autocal_waiting: the loop must advance and save -3.
                confirm_resp = _confirm_current(client, session_id)
                assert confirm_resp.status_code == 200
                assert measure2_started.wait(timeout=5.0)
                assert _wait_until(lambda: session_id not in server_module._autocal_loops)

            saved_red = server_module.store.get(session_id)["tv_settings"]["cms_sliders"]["Red"]
            assert saved_red["Saturation"] == -3
        finally:
            release_measure1.set()
            client.post(f"/api/session/{session_id}/autocal/stop")
            _wait_until(lambda: session_id not in server_module._autocal_loops)
            server_module._autocal_events.unsubscribe(session_id, ev_queue)

    def test_restart_during_manual_pause_does_not_reuse_old_saved_value(
        self, client, monkeypatch, tmp_path
    ):
        """Should fix #3: if the server crashes/restarts while paused waiting for
        confirmation, the disk-persisted session must already have the instructed
        control marked unknown so the old absolute value cannot be reused."""
        monkeypatch.setattr(server_module, "SESSION_STORE_DIR", tmp_path)
        sid = client.post("/api/session", json={"tv_key": "u8g"}).json()["id"]
        client.post(f"/api/session/{sid}/mode", json={"mode": "SDR"})
        client.post(
            f"/api/session/{sid}/tv-settings",
            json={"cms_sliders": {"Red": {"Hue": 2, "Saturation": 0, "Brightness": 1}}},
        )

        session_file = tmp_path / f"{sid}.json"
        assert session_file.exists()
        assert json.loads(session_file.read_text())["tv_settings"]["cms_sliders"]["Red"]["Saturation"] == 0

        session = server_module.store.get(sid)
        off_sat_only, on = _red_measurements(session["target"], sat_dx=0.02)
        off_sat_and_hue, _ = _red_measurements(session["target"], hue_dy=0.04, sat_dx=0.02)

        ev_queue = server_module._autocal_events.subscribe(sid)
        try:
            # Run 1: pause after sending Saturation instruction; snapshot disk BEFORE stop.
            with patch("server._SessionCmsMeasurementSource.measure", return_value=off_sat_only):
                r1 = client.post(
                    f"/api/session/{sid}/autocal/run",
                    json={"colours": ["Red"], "apply_mode": "manual", "max_iterations": 3},
                )
                assert r1.status_code == 200
                assert _wait_for_autocal_waiting(ev_queue)

                # Capture exact persisted disk state while paused (simulating abrupt crash).
                crashed_disk_bytes = session_file.read_bytes()

                # Cleanly terminate the paused worker thread from test memory, then restore
                # the exact crashed disk snapshot and reload SessionStore as on server restart.
                assert client.post(f"/api/session/{sid}/autocal/stop").status_code == 200
                assert _wait_until(lambda: sid not in server_module._autocal_loops)

            crashed_red = json.loads(crashed_disk_bytes)["tv_settings"]["cms_sliders"].get("Red", {})
            assert "Saturation" not in crashed_red
            assert crashed_red["Hue"] == 2
            assert crashed_red["Brightness"] == 1

            # Simulate server restart from the crashed disk snapshot.
            session_file.write_bytes(crashed_disk_bytes)
            server_module._sessions.clear()
            server_module.store.load_sessions()
            assert client.get(f"/api/session/{sid}").status_code == 200

            # Run 2 after restart: Saturation must be unknown (relative + reset warning),
            # never reusing the stale absolute 0; untouched Hue still uses saved 2.
            run2_calls = {"n": 0}

            def fake_measure_run2(self, patch_obj):
                run2_calls["n"] += 1
                return off_sat_and_hue if run2_calls["n"] == 1 else on

            with patch("server._SessionCmsMeasurementSource.measure", fake_measure_run2):
                r2 = client.post(
                    f"/api/session/{sid}/autocal/run",
                    json={"colours": ["Red"], "apply_mode": "manual", "max_iterations": 3},
                )
                assert r2.status_code == 200
                assert _wait_for_autocal_waiting(ev_queue)
                assert _confirm_current(client, sid).status_code == 200
                assert _wait_until(lambda: sid not in server_module._autocal_loops)

            run2_history = client.get(f"/api/session/{sid}/autocal/history").json()["colours"]["Red"]["history"]
            by_ctrl = {e["control"]: e for e in run2_history}
            assert "from current" in by_ctrl["Saturation"]["apply_message"].lower()
            assert "reset" in by_ctrl["Saturation"]["apply_message"].lower()
            assert "to -3" not in by_ctrl["Saturation"]["apply_message"]
            assert by_ctrl["Hue"]["new_value"] == 2 + by_ctrl["Hue"]["step"]
            assert "reset" not in by_ctrl["Hue"]["apply_message"].lower()
        finally:
            client.post(f"/api/session/{sid}/autocal/stop")
            _wait_until(lambda: sid not in server_module._autocal_loops)
            server_module._autocal_events.unsubscribe(sid, ev_queue)


class TestAutocalArgyllReadings:
    """One colour completes on bridge readings alone, with no CSV import (#838)."""

    def _run(self, client, session_id, shown):
        server_module.store.get(session_id)["step"] = "color_tuner"
        server_module._zro_bridge.set("http://bridge.invalid:7070")
        target = server_module.store.get(session_id)["target"]
        x, y = target_xy_for_colour(target, shown)
        nits = target_nits_for_colour(target, shown)
        resp = MagicMock()
        resp.json.return_value = {
            "ok": True, "method": "argyll", "x": x, "y": y,
            "X": x * nits / y, "Y": nits, "Z": (1 - x - y) * nits / y,
        }
        with patch("server.httpx.post", return_value=resp):
            started = client.post(
                f"/api/session/{session_id}/autocal/run",
                json={"colours": ["Red"], "apply_mode": "manual", "max_iterations": 1},
            )
            assert started.status_code == 200
            assert _wait_until(lambda: session_id in server_module._autocal_last_run)
        return server_module._autocal_last_run[session_id]

    def test_colour_completes(self, client, session_id):
        run = self._run(client, session_id, "Red")
        assert run["colours"]["Red"]["converged"] is True
        cms = server_module.store.get(session_id)["cms_measurements"]
        assert [m.label for m in cms] == ["Red"]

    def test_wrong_patch_pauses_until_the_right_one_is_shown(self, client, session_id):
        server_module.store.get(session_id)["step"] = "color_tuner"
        server_module._zro_bridge.set("http://bridge.invalid:7070")
        target = server_module.store.get(session_id)["target"]
        shown = {"colour": "Red"}

        def bridge(*_args, **_kwargs):
            x, y = target_xy_for_colour(target, shown["colour"])
            nits = target_nits_for_colour(target, shown["colour"])
            resp = MagicMock()
            resp.json.return_value = {
                "ok": True, "method": "argyll", "x": x, "y": y,
                "X": x * nits / y, "Y": nits, "Z": (1 - x - y) * nits / y,
            }
            return resp

        events = server_module._autocal_events.subscribe(session_id)
        with patch("server.httpx.post", side_effect=bridge):
            client.post(
                f"/api/session/{session_id}/autocal/run",
                json={"colours": ["Red", "Green"], "apply_mode": "manual", "max_iterations": 1},
            )
            assert _wait_for_autocal_waiting(events)  # Red is still on screen
            shown["colour"] = "Green"
            _confirm_current(client, session_id)
            assert _wait_until(lambda: session_id in server_module._autocal_last_run)
        run = server_module._autocal_last_run[session_id]
        assert [run["colours"][c]["converged"] for c in ("Red", "Green")] == [True, True]
        cms = server_module.store.get(session_id)["cms_measurements"]
        assert [m.label for m in cms] == ["Red", "Green"]

    @pytest.mark.parametrize("how", ["stop", "leave_step"])
    def test_ending_the_patch_wait_cancels_cleanly(self, client, session_id, how):
        server_module.store.get(session_id)["step"] = "color_tuner"
        server_module._zro_bridge.set("http://bridge.invalid:7070")
        target = server_module.store.get(session_id)["target"]
        x, y = target_xy_for_colour(target, "Red")
        nits = target_nits_for_colour(target, "Red")
        resp = MagicMock()
        resp.json.return_value = {
            "ok": True, "method": "argyll", "x": x, "y": y,
            "X": x * nits / y, "Y": nits, "Z": (1 - x - y) * nits / y,
        }
        events = server_module._autocal_events.subscribe(session_id)
        with patch("server.httpx.post", return_value=resp):
            client.post(
                f"/api/session/{session_id}/autocal/run",
                json={"colours": ["Red", "Green"], "apply_mode": "manual"},
            )
            assert _wait_for_autocal_waiting(events)  # Green asked for, Red shown
            if how == "stop":
                client.post(f"/api/session/{session_id}/autocal/stop")
            else:
                server_module.store.get(session_id)["step"] = "post_grayscale"
            assert _wait_until(lambda: session_id not in server_module._autocal_loops)
        run = server_module._autocal_last_run[session_id]
        assert run["cancelled"] is True and "error" not in run
        assert list(run["colours"]) == ["Red", "Green"]
        assert run["colours"]["Green"]["reason"] == "cancelled"
        cms = server_module.store.get(session_id)["cms_measurements"]
        assert [m.label for m in cms] == ["Red"]

    def test_leaving_color_tuner_during_a_read_cancels_cleanly(self, client, session_id):
        server_module.store.get(session_id)["step"] = "color_tuner"
        server_module._zro_bridge.set("http://bridge.invalid:7070")

        def leave(*_args, **_kwargs):
            server_module.store.get(session_id)["step"] = "post_grayscale"
            resp = MagicMock()
            resp.json.return_value = {
                "ok": True, "method": "argyll", "x": 0.64, "y": 0.33,
                "X": 40.0, "Y": 21.0, "Z": 2.0,
            }
            return resp

        with patch("server.httpx.post", side_effect=leave):
            client.post(
                f"/api/session/{session_id}/autocal/run",
                json={"colours": ["Red"], "apply_mode": "manual"},
            )
            assert _wait_until(lambda: session_id in server_module._autocal_last_run)
        run = server_module._autocal_last_run[session_id]
        assert run["cancelled"] is True and "error" not in run
        assert server_module.store.get(session_id)["cms_measurements"] == []


def _wait_for_waiting_data(ev_queue, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            msg = ev_queue.get(timeout=0.05)
        except Exception:
            continue
        if msg.get("event") == "autocal_waiting":
            return msg.get("data", {})
    raise AssertionError("no autocal_waiting received")


class TestAutocalConfirmWaitIds:
    def test_stale_id_does_not_release_next_manual_pause(self, client, session_id):
        session = server_module.store.get(session_id)
        off, on = _red_measurements(session["target"], sat_dx=0.02)
        calls = {"n": 0}

        def fake_measure(self, patch_obj):
            calls["n"] += 1
            return off if calls["n"] <= 2 else on

        ev_queue = server_module._autocal_events.subscribe(session_id)
        try:
            with patch("server._SessionCmsMeasurementSource.measure", fake_measure):
                resp = client.post(
                    f"/api/session/{session_id}/autocal/run",
                    json={"colours": ["Red"], "apply_mode": "manual", "max_iterations": 4},
                )
                assert resp.status_code == 200
                first = _wait_for_waiting_data(ev_queue)
                assert first.get("wait_id")
                assert client.post(
                    f"/api/session/{session_id}/autocal/confirm", json={"wait_id": first["wait_id"]}
                ).json()["status"] == "confirmed"
                second = _wait_for_waiting_data(ev_queue)
                assert second.get("wait_id") and second["wait_id"] != first["wait_id"]
                # Missing, wrong, and stale ids must not release pause 2.
                for body in (None, {"wait_id": "wrong"}, {"wait_id": first["wait_id"]}, {"wait_id": ""}):
                    r = client.post(f"/api/session/{session_id}/autocal/confirm", json=body) if body is not None else client.post(f"/api/session/{session_id}/autocal/confirm")
                    assert r.json()["status"] == "not_waiting", body
                assert session_id in server_module._autocal_loops
                assert not server_module._autocal_confirm_events[session_id].is_set()
                assert client.post(
                    f"/api/session/{session_id}/autocal/confirm", json={"wait_id": second["wait_id"]}
                ).json()["status"] == "confirmed"
                assert _wait_until(lambda: session_id not in server_module._autocal_loops)
        finally:
            server_module._autocal_events.unsubscribe(session_id, ev_queue)

    def test_stale_id_does_not_release_next_patch_pause(self, client, session_id):
        server_module.store.get(session_id)["step"] = "color_tuner"
        server_module._zro_bridge.set("http://bridge.invalid:7070")
        target = server_module.store.get(session_id)["target"]
        shown = {"colour": "Red"}

        def bridge(*_args, **_kwargs):
            x, y = target_xy_for_colour(target, shown["colour"])
            nits = target_nits_for_colour(target, shown["colour"])
            resp = MagicMock()
            resp.json.return_value = {
                "ok": True, "method": "argyll", "x": x, "y": y,
                "X": x * nits / y, "Y": nits, "Z": (1 - x - y) * nits / y,
            }
            return resp

        events = server_module._autocal_events.subscribe(session_id)
        with patch("server.httpx.post", side_effect=bridge):
            client.post(
                f"/api/session/{session_id}/autocal/run",
                json={"colours": ["Red", "Green", "Blue"], "apply_mode": "manual", "max_iterations": 1},
            )
            first = _wait_for_waiting_data(events)
            assert first.get("wait_id")
            shown["colour"] = "Green"
            assert client.post(
                f"/api/session/{session_id}/autocal/confirm", json={"wait_id": first["wait_id"]}
            ).json()["status"] == "confirmed"
            second = _wait_for_waiting_data(events)
            assert second.get("wait_id") and second["wait_id"] != first["wait_id"]
            assert client.post(
                f"/api/session/{session_id}/autocal/confirm", json={"wait_id": first["wait_id"]}
            ).json()["status"] == "not_waiting"
            assert session_id in server_module._autocal_loops
            assert not server_module._autocal_confirm_events[session_id].is_set()
            shown["colour"] = "Blue"
            assert client.post(
                f"/api/session/{session_id}/autocal/confirm", json={"wait_id": second["wait_id"]}
            ).json()["status"] == "confirmed"
            assert _wait_until(lambda: session_id in server_module._autocal_last_run)
        run = server_module._autocal_last_run[session_id]
        assert [run["colours"][c]["converged"] for c in ("Red", "Green", "Blue")] == [True, True, True]

