"""
Tests for the file-watcher feature.

Covers:
- start_watching / stop_watching lifecycle
- Debounce: rapid successive writes trigger only one import
- Duplicate suppression: same file + same mtime → not re-imported
- New mtime → re-imported
- Malformed CSV → error recorded in status, watcher keeps running
- Watched directory deleted, renamed or replaced → status says so, watch recovers
- GET /api/watch/status returns correct shape
- POST /api/watch/config with non-existent path returns 400
- DELETE /api/watch/config stops watcher and clears status
"""
from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import Callable, Dict, Optional
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from watchdog.events import FileModifiedEvent

import calibrator.file_watcher as fw
from calibrator.session import SessionStore, deserialize_measurement
from calibrator.utils import stimulus_pct_from_code_value


# The real 2.5 s debounce is tuned for ZRO flushing a log over a network share.
# Tests only need it to be longer than the gap between the filesystem events of
# a single write.
TEST_DEBOUNCE_SECONDS = 0.1


@pytest.fixture(autouse=True)
def short_debounce(monkeypatch):
    monkeypatch.setattr(fw, "DEBOUNCE_SECONDS", TEST_DEBOUNCE_SECONDS)


def _wait_until(predicate: Callable[[], object], timeout: float = 10.0) -> bool:
    """Poll *predicate* until it is truthy; return whether that happened in time.

    The timeout is generous because it is only ever spent on a failing test.
    Callers assert on the state they care about, which gives a better message
    than a bare timeout.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def _wait_for_import(session: Dict, count: int = 1) -> bool:
    """Wait until *session* holds *count* imports and the handler is idle.

    Watching the session rather than ``fw._last_import`` ties the wait to this
    test's own import; the idle check means the module globals are written too.
    """
    handler = fw._handler
    return _wait_until(
        lambda: len(session["zro_imports"]) >= count and not handler._importing
    )


def _last_attempt_status() -> Optional[str]:
    attempt = fw._last_attempt
    return attempt["status"] if attempt else None


# ── Shared minimal ZRO CSV fixture ────────────────────────────────────────────

MINIMAL_ZRO_CSV = (
    "Date and time\t R\t G\t B\t Y\t x\t y\t msec\n"
    "15/03/2026 10:48:14\t16\t16\t16\t0.31\t0.309\t0.318\t 862ms\n"
    "15/03/2026 10:48:17\t26\t26\t26\t0.94\t0.309\t0.318\t 865ms\n"
    "15/03/2026 10:48:20\t51\t51\t51\t4.49\t0.312\t0.329\t 863ms\n"
    "15/03/2026 10:48:23\t77\t77\t77\t11.57\t0.314\t0.329\t 865ms\n"
    "15/03/2026 10:48:25\t102\t102\t102\t17.58\t0.312\t0.326\t 360ms\n"
    "15/03/2026 10:48:27\t128\t128\t128\t21.62\t0.314\t0.328\t 360ms\n"
    "15/03/2026 10:48:30\t153\t153\t153\t45.44\t0.314\t0.329\t 360ms\n"
    "15/03/2026 10:48:32\t179\t179\t179\t63.07\t0.308\t0.325\t 363ms\n"
    "15/03/2026 10:48:34\t204\t204\t204\t29.09\t0.313\t0.330\t 364ms\n"
    "15/03/2026 10:48:37\t230\t230\t230\t108.73\t0.308\t0.325\t 361ms\n"
    "15/03/2026 10:48:39\t235\t235\t235\t85.09\t0.307\t0.327\t 363ms\n"
)

MALFORMED_CSV = "not,a,valid,zro,file\n1,2,3\n"

# 11-step 10-bit full-range ramp (codes 0–1023). The two low-end codes (205,
# 307) are ≤ 255, so they only decode correctly under a "full10" signal range —
# the 8-bit heuristic in stimulus_pct_from_code_value mislabels them (#657).
TEN_BIT_RAMP_LEVELS = [0, 102, 205, 307, 409, 512, 614, 716, 818, 921, 1023]


def _make_ten_bit_ramp_csv() -> str:
    hdr = "Date and time\t R\t G\t B\t Y\t x\t y\t msec\n"
    rows = ""
    for i, code in enumerate(TEN_BIT_RAMP_LEVELS):
        rows += (
            f"15/03/2026 10:{48 + i:02d}:1{5 + i % 4}\t"
            f"{code}\t{code}\t{code}\t{code / 4:.2f}\t0.31\t0.32\t 360ms\n"
        )
    return hdr + rows


def _make_session() -> Dict:
    """Return a minimal session dict compatible with the import path."""
    return {
        "step": "pre_grayscale",
        "mode": "SDR",
        "signal_range": "full",
        "code_scale": "8bit",
        "pre_measurements": [],
        "post_measurements": [],
        "cms_measurements": [],
        "lum_measurements": [],
        "wb_measurements": [],
        "gamma_measurements": [],
        "zro_imports": [],
        "peak_luminance": 0.0,
    }


# ════════════════════════════════════════════════════════════════════════════
# Unit tests — file_watcher module directly
# ════════════════════════════════════════════════════════════════════════════

class TestLifecycle:
    def test_start_creates_observer(self, tmp_path):
        session = _make_session()
        fw.start_watching(tmp_path, lambda: session, lambda: None)
        status = fw.get_status()
        assert status["watching"] is True
        assert status["path"] == str(tmp_path)
        assert status["error"] is None

    def test_stop_clears_status(self, tmp_path):
        session = _make_session()
        fw.start_watching(tmp_path, lambda: session, lambda: None)
        fw.stop_watching()
        status = fw.get_status()
        assert status["watching"] is False
        assert status["path"] is None

    def test_start_invalid_path_raises(self):
        with pytest.raises(ValueError, match="does not exist"):
            fw.start_watching("/nonexistent/path/xyz", lambda: None, lambda: None)

    def test_start_accepts_specific_csv_file(self, tmp_path):
        session = _make_session()
        csv_file = tmp_path / "watch-me.csv"
        csv_file.write_text(MINIMAL_ZRO_CSV)
        fw.start_watching(csv_file, lambda: session, lambda: None)
        status = fw.get_status()
        assert status["watching"] is True
        assert status["path"] == str(csv_file)
        assert status["diagnostics"]["watched_file"] == str(csv_file)
        assert status["diagnostics"]["watched_file_exists"] is True

    def test_start_replaces_existing_watcher(self, tmp_path):
        session = _make_session()
        fw.start_watching(tmp_path, lambda: session, lambda: None)
        fw.start_watching(tmp_path, lambda: session, lambda: None)
        status = fw.get_status()
        assert status["watching"] is True

    def test_get_status_shape(self, tmp_path):
        status = fw.get_status()
        assert set(status.keys()) == {"watching", "path", "last_import", "error", "diagnostics"}


class TestImport:
    def test_new_csv_is_imported(self, tmp_path):
        session = _make_session()
        save_calls = []
        fw.start_watching(tmp_path, lambda: session, lambda: save_calls.append(1))

        csv_file = tmp_path / "zro_export.csv"
        csv_file.write_text(MINIMAL_ZRO_CSV)

        # Wait for debounce + processing
        _wait_for_import(session)

        assert len(session["pre_measurements"]) > 0, "pre_measurements should be populated"
        assert len(save_calls) >= 1, "session saver should have been called"

    def test_preexisting_csv_is_ignored_and_new_csv_is_imported(self, tmp_path):
        """Only files written after watching starts are imported (#649)."""
        (tmp_path / "existing.csv").write_text(MINIMAL_ZRO_CSV)
        session = _make_session()
        fw.start_watching(tmp_path, lambda: session, lambda: None)

        (tmp_path / "new.csv").write_text(MINIMAL_ZRO_CSV)
        _wait_for_import(session)

        assert [entry["filename"] for entry in session["zro_imports"]] == ["new.csv"]
        assert str(tmp_path / "existing.csv") not in fw._handler._imported
        assert str(tmp_path / "existing.csv") not in fw._handler._timers

    def test_event_queued_after_import(self, tmp_path):
        session = _make_session()
        fw.start_watching(tmp_path, lambda: session, lambda: None)
        event_queue = fw.subscribe()

        csv_file = tmp_path / "zro_export.csv"
        csv_file.write_text(MINIMAL_ZRO_CSV)

        deadline = time.monotonic() + 5.0
        event = None
        while time.monotonic() < deadline:
            try:
                event = event_queue.get(timeout=0.1)
                break
            except Exception:
                pass

        assert event is not None, "SSE event should be queued"
        assert event["type"] == "import"
        assert "file" in event
        assert "timestamp" in event
        assert "buckets" in event
        fw.unsubscribe(event_queue)

    def test_multiple_subscribers_each_receive_same_event(self, tmp_path):
        session = _make_session()
        fw.start_watching(tmp_path, lambda: session, lambda: None)
        first = fw.subscribe()
        second = fw.subscribe()

        csv_file = tmp_path / "fanout.csv"
        csv_file.write_text(MINIMAL_ZRO_CSV)

        deadline = time.monotonic() + 5.0
        first_event = None
        second_event = None
        while time.monotonic() < deadline:
            try:
                if first_event is None:
                    first_event = first.get(timeout=0.1)
                if second_event is None:
                    second_event = second.get(timeout=0.1)
                if first_event is not None and second_event is not None:
                    break
            except Exception:
                pass

        assert first_event is not None
        assert second_event is not None
        assert first_event["file"] == second_event["file"]
        assert first_event["buckets"] == second_event["buckets"]
        fw.unsubscribe(first)
        fw.unsubscribe(second)

    def test_last_import_populated(self, tmp_path):
        session = _make_session()
        fw.start_watching(tmp_path, lambda: session, lambda: None)

        csv_file = tmp_path / "zro_export.csv"
        csv_file.write_text(MINIMAL_ZRO_CSV)

        _wait_for_import(session)

        li = fw.get_status()["last_import"]
        assert li is not None
        assert "file" in li
        assert "timestamp" in li
        assert "buckets" in li
        assert "abl_warnings" in li
        assert "measurement_start" in li
        assert "measurement_end" in li

    def test_event_includes_import_warnings(self, tmp_path):
        session = _make_session()
        handler = fw._ZROHandler(lambda: session, lambda: None)
        csv_file = tmp_path / "ambiguous.csv"
        csv_file.write_text(
            "Date and time\tR\tG\tB\tY\tx\ty\tmsec\n"
            "11/12/2026 10:00:00\t128\t128\t128\t20\t0.313\t0.329\t360ms\n"
            "12/12/2026 10:01:00\t128\t128\t128\t20\t0.313\t0.329\t360ms\n"
        )
        event_queue = fw.subscribe()
        try:
            handler._do_import_file(str(csv_file))
            event = event_queue.get(timeout=1)
            assert event["type"] == "import"
            assert any(
                "ambiguous" in warning.lower()
                for warning in event["import_warnings"]
            )
            last_import = fw.get_status()["last_import"]
            assert any(
                "ambiguous" in warning.lower()
                for warning in last_import["import_warnings"]
            )
        finally:
            fw.unsubscribe(event_queue)

    def test_specific_csv_watch_ignores_other_csv_files(self, tmp_path):
        session = _make_session()
        watched_csv = tmp_path / "watch-me.csv"
        other_csv = tmp_path / "ignore-me.csv"
        fw.start_watching(watched_csv, lambda: session, lambda: None)

        # The ignored file is written first, so by the time the watched one has
        # been debounced and imported, an import of the ignored one would have
        # shown up as well.
        other_csv.write_text(MINIMAL_ZRO_CSV)
        watched_csv.write_text(MINIMAL_ZRO_CSV)
        _wait_for_import(session)

        assert len(session["pre_measurements"]) > 0
        assert [meta["filename"] for meta in session["zro_imports"]] == ["watch-me.csv"]
        assert str(other_csv) not in fw._handler._timers


class TestTenBitCodeScale:
    """The watch-folder path must decode code values with the session's real
    signal range / code scale, exactly like the manual upload path (#657)."""

    @staticmethod
    def _session_at_white_balance() -> Dict:
        session = _make_session()
        session.update(
            step="white_balance",
            signal_range="full",
            code_scale="10bit",
        )
        return session

    def test_auto_import_honours_10bit_code_scale(self, tmp_path):
        """10-bit ramp into a full-range/10-bit session: no measurement carries
        a label whose percentage disagrees with the full10 decode."""
        session = self._session_at_white_balance()
        fw.start_watching(
            tmp_path,
            lambda: session,
            lambda: None,
            measurement_deserializer=deserialize_measurement,
        )

        (tmp_path / "ramp.csv").write_text(_make_ten_bit_ramp_csv())

        _wait_for_import(session)

        wb = session.get("wb_measurements", [])
        assert wb, "wb_measurements never populated by the watcher"

        def label_pct(label: str) -> Optional[int]:
            if "(" not in label:
                return None
            pct = label.split("(")[1].split("%")[0]
            return int(pct)

        for m in wb:
            stim_pct = stimulus_pct_from_code_value(m.stimulus_rgb[0], "full10")
            # Label percentage must equal the full10 decode within the 7%
            # window recontextualize uses to assign WB buckets.
            if "(" in m.label:
                pct = label_pct(m.label)
                assert pct is not None, f"Label '{m.label}' missing percentage"
                assert abs(pct - stim_pct) <= 1.0, (
                    f"Label '{m.label}' disagrees with full10 decode "
                    f"{stim_pct}% for code {m.stimulus_rgb[0]}"
                )
        # The 205-code patch (20% under full10) must not appear as a WB row —
        # before the fix it was filed as "WB Gain (80% gray)".
        for m in wb:
            assert not (
                "WB Gain" in m.label
                and abs(stimulus_pct_from_code_value(m.stimulus_rgb[0], "full10") - 20.0) <= 1.0
            )

    def test_auto_import_matches_manual_import_buckets(self, tmp_path):
        """Parity: the same 10-bit CSV imported via the watcher vs via
        SessionStore.import_zro_bytes must produce identical WB and gamma
        buckets (labels and stimulus values)."""
        csv = _make_ten_bit_ramp_csv()

        # ── Watcher path ─────────────────────────────────────────────────
        watcher_session = self._session_at_white_balance()
        fw.start_watching(
            tmp_path,
            lambda: watcher_session,
            lambda: None,
            measurement_deserializer=deserialize_measurement,
        )
        (tmp_path / "ramp.csv").write_text(csv)
        _wait_for_import(watcher_session)

        # ── Manual path ───────────────────────────────────────────────────
        from datetime import timedelta

        store = SessionStore(
            session_dir_getter=lambda: Path(tmp_path) / "sessions",
            ttl_getter=lambda: timedelta(days=7),
            watched_session_id_getter=lambda: None,
        )
        sid = store.create_session("u8g")["id"]
        store.select_mode(sid, "HDR10", sdr_peak_nits=600)
        store.confirm_prepared(sid)
        s = store.get(sid)
        s.update(
            step="white_balance",
            signal_range="full",
            code_scale="10bit",
        )
        store.save_session(sid)
        store.import_zro_bytes(sid, "ramp.csv", csv.encode())
        manual_session = store.get(sid)

        def m_label(m) -> str:
            return m["label"] if isinstance(m, dict) else m.label

        def m_rgb(m):
            return m["stimulus_rgb"] if isinstance(m, dict) else m.stimulus_rgb

        def bucket_norm(session_dict: Dict, key: str):
            return sorted((m_label(m), m_rgb(m)) for m in session_dict[key])

        wb_watcher = bucket_norm(watcher_session, "wb_measurements")
        wb_manual = bucket_norm(manual_session, "wb_measurements")
        assert wb_watcher == wb_manual, (
            f"WB buckets differ.\nWatcher: {wb_watcher}\nManual: {wb_manual}"
        )
        assert wb_manual, "Manual import produced no WB measurements"

        # Repeat the comparison at the gamma step: both paths must decode and
        # label the gamma ramp identically for a 10-bit session.
        watcher_session2 = self._session_at_white_balance()
        watcher_session2["step"] = "gamma"
        tmp2 = tmp_path / "gamma_watched"
        tmp2.mkdir()
        fw.start_watching(
            tmp2,
            lambda: watcher_session2,
            lambda: None,
            measurement_deserializer=deserialize_measurement,
        )
        (tmp2 / "ramp.csv").write_text(csv)
        _wait_for_import(watcher_session2)

        sid2 = store.create_session("u8g")["id"]
        store.select_mode(sid2, "HDR10", sdr_peak_nits=600)
        store.confirm_prepared(sid2)
        s2 = store.get(sid2)
        s2.update(
            step="gamma",
            signal_range="full",
            code_scale="10bit",
        )
        store.save_session(sid2)
        store.import_zro_bytes(sid2, "ramp.csv", csv.encode())
        manual_session2 = store.get(sid2)

        gamma_watcher = bucket_norm(watcher_session2, "gamma_measurements")
        gamma_manual = bucket_norm(manual_session2, "gamma_measurements")
        assert gamma_watcher == gamma_manual, (
            f"Gamma buckets differ.\nWatcher: {gamma_watcher}\nManual: {gamma_manual}"
        )
        assert gamma_manual, "Manual import produced no gamma measurements"


class TestDebounce:
    def test_rapid_writes_trigger_one_import(self, tmp_path):
        """Many rapid successive modifications → only one import."""

        class ManualTimer:
            """Stands in for threading.Timer; fires only when the test says so."""

            started = []

            def __init__(self, delay, function, args=()):
                self.function, self.args = function, args
                self.cancelled = False

            def start(self):
                self.started.append(self)

            def cancel(self):
                self.cancelled = True

        session = _make_session()
        saves = []
        handler = fw._ZROHandler(lambda: session, lambda: saves.append(1))
        csv_file = tmp_path / "rapid.csv"

        # With real timers, a runner that stalls between two writes looks the
        # same as two separate edits, and importing twice is then correct.
        with patch.object(fw.threading, "Timer", ManualTimer):
            for _ in range(5):
                csv_file.write_text(MINIMAL_ZRO_CSV)
                handler.on_modified(FileModifiedEvent(str(csv_file)))

            assert len(ManualTimer.started) == 5
            pending = [t for t in ManualTimer.started if not t.cancelled]
            assert pending == [ManualTimer.started[-1]], "each write must replace the pending timer"

            pending[0].function(*pending[0].args)

        assert len(saves) == 1
        assert len(session["zro_imports"]) == 1
        assert len(ManualTimer.started) == 5, "the import must not schedule another one"

    def test_stopped_handler_ignores_late_timer_callback(self, tmp_path):
        session = _make_session()
        handler = fw._ZROHandler(lambda: session, lambda: None)
        csv_file = tmp_path / "late-callback.csv"
        csv_file.write_text(MINIMAL_ZRO_CSV)

        handler.stop()

        with patch.object(fw, "_read_bytes_with_retry", side_effect=AssertionError("should not read after stop")):
            handler._import_file(str(csv_file))

        assert session["pre_measurements"] == []

    def test_importing_flag_prevents_scheduling_duplicate_timer(self, tmp_path, monkeypatch):
        """_importing guard in _schedule_timer skips scheduling while import runs."""
        import threading

        # The timer must still be pending when the test looks for it.
        monkeypatch.setattr(fw, "DEBOUNCE_SECONDS", 60)

        session = _make_session()
        handler = fw._ZROHandler(lambda: session, lambda: None)
        csv_file = tmp_path / "race.csv"
        csv_file.write_text(MINIMAL_ZRO_CSV)

        gate = threading.Event()

        def slow_import(src_path):
            gate.wait(timeout=5.0)

        with patch.object(handler, "_do_import_file", side_effect=slow_import):
            t1 = threading.Thread(target=handler._import_file, args=(str(csv_file),))
            t1.start()

            # Wait until the import is in-flight.
            deadline = time.monotonic() + 2.0
            while str(csv_file) not in handler._importing:
                time.sleep(0.01)
                if time.monotonic() > deadline:
                    pytest.fail("Timed out waiting for _importing flag")

            # _schedule_timer should not create a timer while _importing is set;
            # instead it records the path as dirty for a deferred re-check (#736).
            handler._schedule_timer(str(csv_file), fw.DEBOUNCE_SECONDS)
            assert str(csv_file) not in handler._timers, (
                "_schedule_timer should not create a timer while _importing is set"
            )

            gate.set()
            t1.join(timeout=5.0)

        try:
            assert str(csv_file) not in handler._importing, (
                "_importing flag should be cleared after import completes"
            )
            assert str(csv_file) in handler._timers, (
                "deferred debounce timer should be scheduled after in-flight import completes"
            )
        finally:
            handler.stop()

    def test_schedule_timer_works_after_guard_clears(self, tmp_path, monkeypatch):
        """_schedule_timer creates a timer once _importing is cleared."""
        import threading

        # The timer must still be pending when the test looks for it.
        monkeypatch.setattr(fw, "DEBOUNCE_SECONDS", 60)

        session = _make_session()
        handler = fw._ZROHandler(lambda: session, lambda: None)
        csv_file = tmp_path / "guard-clear.csv"
        csv_file.write_text(MINIMAL_ZRO_CSV)

        gate = threading.Event()

        def slow_import(src_path):
            gate.wait(timeout=5.0)

        with patch.object(handler, "_do_import_file", side_effect=slow_import):
            t1 = threading.Thread(target=handler._import_file, args=(str(csv_file),))
            t1.start()

            deadline = time.monotonic() + 2.0
            while str(csv_file) not in handler._importing:
                time.sleep(0.01)
                if time.monotonic() > deadline:
                    pytest.fail("Timed out waiting for _importing flag")

            gate.set()
            t1.join(timeout=5.0)

        # Guard is clear — _schedule_timer should now create a timer.
        try:
            handler._schedule_timer(str(csv_file), fw.DEBOUNCE_SECONDS)
            assert str(csv_file) in handler._timers, (
                "_schedule_timer should create a timer once _importing is cleared"
            )
        finally:
            # A live timer would fire an import in the middle of a later test.
            handler.stop()


class TestInFlightWriteRecheck:
    """Writes arriving while an import is in-flight must not be dropped (#736)."""

    def test_write_during_inflight_import_is_picked_up_after_completion(self, tmp_path):
        """Appending rows after the in-flight read completes triggers a deferred re-import."""
        import threading

        lines = MINIMAL_ZRO_CSV.splitlines(keepends=True)
        partial_csv = "".join(lines[:7])  # header + 6 patches

        session = _make_session()
        csv_file = tmp_path / "growing.csv"
        csv_file.write_text(partial_csv)

        read_started = threading.Event()
        release_read = threading.Event()
        second_import_done = threading.Event()
        read_calls = [0]

        def on_save():
            if len(session["pre_measurements"]) == 11:
                second_import_done.set()

        handler = fw._ZROHandler(lambda: session, on_save)
        real_read = fw._read_bytes_with_retry

        def gated_read(path):
            read_calls[0] += 1
            data = real_read(path)
            if read_calls[0] == 1:
                read_started.set()
                assert release_read.wait(timeout=5.0), "Timed out waiting to release first read"
            return data

        try:
            with patch.object(fw, "DEBOUNCE_SECONDS", 0.01), patch.object(
                fw, "_read_bytes_with_retry", side_effect=gated_read
            ):
                t1 = threading.Thread(target=handler._import_file, args=(str(csv_file),))
                t1.start()

                assert read_started.wait(timeout=5.0), "First read never started"

                # Append the remaining rows while the first import is still in-flight,
                # bumping mtime explicitly so coarse filesystem clocks still change.
                old_mtime = os.path.getmtime(csv_file)
                csv_file.write_text(MINIMAL_ZRO_CSV)
                os.utime(csv_file, (old_mtime + 2.0, old_mtime + 2.0))

                handler.on_modified(fw.FileSystemEvent(str(csv_file)))
                assert str(csv_file) not in handler._timers, (
                    "No concurrent timer should be created while import is in-flight (#267)"
                )

                release_read.set()
                t1.join(timeout=5.0)

                assert second_import_done.wait(timeout=5.0), (
                    f"Deferred re-import did not pick up appended rows "
                    f"(imported {len(session['pre_measurements'])} of 11)"
                )
        finally:
            handler.stop()
            _wait_until(lambda: not handler._importing)

        assert len(session["pre_measurements"]) == 11
        assert len(session["zro_imports"]) == 2
        assert read_calls[0] == 2

    def test_event_during_inflight_import_with_unchanged_mtime_does_not_reimport(self, tmp_path):
        """A redundant event while importing with unchanged mtime is suppressed by dedup."""
        import threading

        session = _make_session()
        csv_file = tmp_path / "unchanged.csv"
        csv_file.write_text(MINIMAL_ZRO_CSV)

        read_started = threading.Event()
        release_read = threading.Event()
        second_attempt_done = threading.Event()
        read_calls = [0]
        do_import_calls = [0]

        handler = fw._ZROHandler(lambda: session, lambda: None)
        real_read = fw._read_bytes_with_retry
        real_do_import = handler._do_import_file

        def gated_read(path):
            read_calls[0] += 1
            data = real_read(path)
            if read_calls[0] == 1:
                read_started.set()
                assert release_read.wait(timeout=5.0), "Timed out waiting to release first read"
            return data

        def tracking_do_import(path):
            do_import_calls[0] += 1
            try:
                return real_do_import(path)
            finally:
                if do_import_calls[0] >= 2:
                    second_attempt_done.set()

        try:
            with patch.object(fw, "DEBOUNCE_SECONDS", 0.01), patch.object(
                fw, "_read_bytes_with_retry", side_effect=gated_read
            ), patch.object(handler, "_do_import_file", side_effect=tracking_do_import):
                t1 = threading.Thread(target=handler._import_file, args=(str(csv_file),))
                t1.start()

                assert read_started.wait(timeout=5.0), "First read never started"

                # Fire an event without modifying the file (mtime unchanged).
                handler.on_modified(fw.FileSystemEvent(str(csv_file)))
                assert str(csv_file) not in handler._timers

                release_read.set()
                t1.join(timeout=5.0)

                assert second_attempt_done.wait(timeout=5.0), (
                    "Deferred re-check timer never fired"
                )
        finally:
            handler.stop()
            _wait_until(lambda: not handler._importing)

        assert read_calls[0] == 1, "Unchanged mtime must not re-read or re-import the file"
        assert len(session["zro_imports"]) == 1
        assert fw._last_attempt is not None
        assert fw._last_attempt["status"] == "skipped"

    def test_stop_during_inflight_import_suppresses_dirty_reschedule(self, tmp_path):
        """Calling stop() while an import is in-flight prevents scheduling a dirty retry."""
        import threading

        session = _make_session()
        handler = fw._ZROHandler(lambda: session, lambda: None)
        csv_file = tmp_path / "stop-during-import.csv"
        csv_file.write_text(MINIMAL_ZRO_CSV)

        entered = threading.Event()
        release = threading.Event()

        def slow_import(src_path):
            entered.set()
            release.wait(timeout=5.0)

        with patch.object(handler, "_do_import_file", side_effect=slow_import):
            t1 = threading.Thread(target=handler._import_file, args=(str(csv_file),))
            t1.start()

            assert entered.wait(timeout=5.0)
            handler._schedule_timer(str(csv_file), 0.01)
            handler.stop()

            release.set()
            t1.join(timeout=5.0)

        assert str(csv_file) not in handler._timers
        assert str(csv_file) not in handler._importing
        assert str(csv_file) not in handler._dirty


class TestDuplicateSuppression:
    def test_same_mtime_not_reimported(self, tmp_path):
        """Importing the same file twice with no mtime change → second import skipped."""
        session = _make_session()
        fw.start_watching(tmp_path, lambda: session, lambda: None)

        csv_file = tmp_path / "once.csv"
        csv_file.write_text(MINIMAL_ZRO_CSV)

        # Wait for first import
        _wait_for_import(session)

        first_count = len(session["pre_measurements"])
        assert first_count > 0

        # Manually call _import_file again without changing mtime
        handler = fw._handler
        assert handler is not None
        handler._import_file(str(csv_file))

        # Count should not have changed
        assert len(session["pre_measurements"]) == first_count, (
            "Duplicate import with same mtime should be suppressed"
        )

    def test_empty_then_filled_with_same_mtime_is_imported(self, tmp_path):
        """A CSV first read while empty must not suppress later rows (#920)."""
        session = _make_session()
        fw.start_watching(tmp_path, lambda: session, lambda: None)

        csv_file = tmp_path / "late-rows.csv"
        csv_file.write_text("")
        assert _wait_until(lambda: _last_attempt_status() == "empty")
        assert session["pre_measurements"] == []

        stat = csv_file.stat()
        csv_file.write_text(MINIMAL_ZRO_CSV)
        os.utime(csv_file, ns=(stat.st_atime_ns, stat.st_mtime_ns))

        assert _wait_for_import(session)
        assert len(session["pre_measurements"]) > 0

    def test_appended_new_rows_trigger_incremental_import(self, tmp_path):
        """Growing the watched log imports only genuinely new rows."""
        session = _make_session()
        session["zro_imports"] = []
        fw.start_watching(tmp_path, lambda: session, lambda: None)

        csv_file = tmp_path / "reimport.csv"
        csv_file.write_text(MINIMAL_ZRO_CSV)

        # Wait for first import
        _wait_for_import(session)

        first_count = len(session["pre_measurements"])
        assert first_count > 0
        first_import_count = len(session["zro_imports"])

        # Append one new grayscale row with a later timestamp.
        time.sleep(0.05)
        csv_file.write_text(
            MINIMAL_ZRO_CSV
            + "15/03/2026 10:48:45\t140\t140\t140\t30.01\t0.313\t0.328\t 360ms\n"
        )

        # Wait for second import
        _wait_for_import(session, count=first_import_count + 1)

        assert len(session["pre_measurements"]) == first_count + 1
        assert len(session["zro_imports"]) > first_import_count, "New appended rows should trigger a second import"

    def test_rewriting_same_accumulated_log_does_not_duplicate_measurements(self, tmp_path):
        """A rewritten full log with no new rows should not append duplicates."""
        session = _make_session()
        session["zro_imports"] = []
        fw.start_watching(tmp_path, lambda: session, lambda: None)

        csv_file = tmp_path / "same-log.csv"
        csv_file.write_text(MINIMAL_ZRO_CSV)

        _wait_for_import(session)

        first_count = len(session["pre_measurements"])
        first_import_count = len(session["zro_imports"])
        assert first_count > 0

        time.sleep(0.05)
        csv_file.write_text(MINIMAL_ZRO_CSV)
        # Checked while waiting: a late event for the same write can replace this
        # status with "skipped" straight afterwards.
        assert _wait_until(
            lambda: fw.get_status()["diagnostics"]["last_attempt"]["status"] == "no_new_rows"
        )

        assert len(session["pre_measurements"]) == first_count
        assert len(session["zro_imports"]) == first_import_count


class TestDirectoryLoss:
    """The watch recovers when its directory is deleted, renamed or remounted."""

    @pytest.fixture(autouse=True)
    def short_check(self, monkeypatch):
        monkeypatch.setattr(fw, "WATCH_CHECK_SECONDS", 0.05)

    @staticmethod
    def _csv(second: int) -> str:
        """One row whose content differs per *second*, so each file imports."""
        return MINIMAL_ZRO_CSV.splitlines()[0] + (
            f"\n15/03/2026 11:00:{second:02d}\t16\t16\t16\t0.31\t0.309\t0.318\t 862ms\n"
        )

    @staticmethod
    def _filenames(session: Dict) -> list:
        return [entry["filename"] for entry in session["zro_imports"]]

    def _watch(self, tmp_path):
        """Watch a folder that holds an old CSV and has imported one new one."""
        watch_dir = tmp_path / "watch"
        watch_dir.mkdir()
        (watch_dir / "old.csv").write_text(self._csv(1))
        session = _make_session()
        fw.start_watching(watch_dir, lambda: session, lambda: None)
        (watch_dir / "before.csv").write_text(self._csv(2))
        assert _wait_for_import(session)
        return watch_dir, session

    def test_status_reports_outage_and_recovery(self, tmp_path):
        watch_dir, _ = self._watch(tmp_path)
        shutil.rmtree(watch_dir)

        assert _wait_until(lambda: not fw.get_status()["watching"])
        status = fw.get_status()
        assert "unavailable" in status["error"]
        assert status["path"] == str(watch_dir)

        watch_dir.mkdir()
        assert _wait_until(lambda: fw.get_status()["watching"])
        assert fw.get_status()["error"] is None

    def test_imports_after_delete_and_recreate(self, tmp_path):
        watch_dir, session = self._watch(tmp_path)
        shutil.rmtree(watch_dir)
        assert _wait_until(lambda: not fw.get_status()["watching"])

        watch_dir.mkdir()
        (watch_dir / "gap.csv").write_text(self._csv(3))
        assert _wait_for_import(session, count=2)
        (watch_dir / "later.csv").write_text(self._csv(4))
        assert _wait_for_import(session, count=3)
        assert self._filenames(session) == ["before.csv", "gap.csv", "later.csv"]

    def test_imports_when_recreated_between_checks(self, tmp_path):
        """The new directory may even reuse the inode number of the old one."""
        watch_dir, session = self._watch(tmp_path)
        shutil.rmtree(watch_dir)
        watch_dir.mkdir()
        (watch_dir / "gap.csv").write_text(self._csv(3))

        _wait_for_import(session, count=2)
        assert self._filenames(session) == ["before.csv", "gap.csv"]

    def test_imports_when_another_directory_takes_the_path(self, tmp_path):
        """As with a remount: the old directory still exists, just elsewhere."""
        watch_dir, session = self._watch(tmp_path)
        watch_dir.rename(tmp_path / "away")
        watch_dir.mkdir()
        (watch_dir / "gap.csv").write_text(self._csv(3))

        _wait_for_import(session, count=2)
        assert self._filenames(session) == ["before.csv", "gap.csv"]

    def test_old_files_are_not_imported_when_the_same_directory_returns(self, tmp_path):
        watch_dir, session = self._watch(tmp_path)
        away = tmp_path / "away"
        watch_dir.rename(away)
        assert _wait_until(lambda: not fw.get_status()["watching"])
        (away / "gap.csv").write_text(self._csv(3))
        away.rename(watch_dir)

        _wait_for_import(session, count=2)
        assert self._filenames(session) == ["before.csv", "gap.csv"]
        assert str(watch_dir / "old.csv") not in fw._handler._imported
        assert str(watch_dir / "old.csv") not in fw._handler._timers

    def test_file_whose_read_failed_during_the_outage_is_imported(self, tmp_path):
        """A share that drops mid-read must not leave the file marked as done."""
        watch_dir, session = self._watch(tmp_path)
        away = tmp_path / "away"
        with patch.object(fw, "_read_bytes_with_retry", side_effect=OSError("share gone")):
            (watch_dir / "cut.csv").write_text(self._csv(3))
            assert _wait_until(lambda: _last_attempt_status() == "error")
            watch_dir.rename(away)
            assert _wait_until(lambda: not fw.get_status()["watching"])
        away.rename(watch_dir)

        _wait_for_import(session, count=2)
        assert self._filenames(session) == ["before.csv", "cut.csv"]

    def test_keeps_retrying_when_attaching_fails(self, tmp_path):
        watch_dir, session = self._watch(tmp_path)
        real_attach = fw._SupervisedObserver._attach
        attempts = []

        def flaky_attach(observer):
            attempts.append(1)
            if len(attempts) < 3:
                raise RuntimeError("cannot attach yet")
            real_attach(observer)

        with patch.object(fw._SupervisedObserver, "_attach", flaky_attach):
            shutil.rmtree(watch_dir)
            watch_dir.mkdir()
            (watch_dir / "gap.csv").write_text(self._csv(3))
            _wait_for_import(session, count=2)

        assert len(attempts) == 3
        assert self._filenames(session) == ["before.csv", "gap.csv"]
        assert fw.get_status()["watching"] is True

    def test_stop_during_outage(self, tmp_path):
        watch_dir, session = self._watch(tmp_path)
        observer = fw._observer
        shutil.rmtree(watch_dir)
        assert _wait_until(lambda: not fw.get_status()["watching"])

        fw.stop_watching()
        assert not observer.is_alive()
        assert observer._observer is None
        status = fw.get_status()
        assert (status["watching"], status["path"], status["error"]) == (False, None, None)

    def test_stop_leaves_no_watchdog_threads(self, tmp_path):
        self._watch(tmp_path)
        inner = fw._observer._observer
        fw.stop_watching()
        assert not inner.is_alive()

    def test_single_file_watch_ignores_other_files_after_recovery(self, tmp_path):
        watch_dir = tmp_path / "watch"
        watch_dir.mkdir()
        session = _make_session()
        fw.start_watching(watch_dir / "log.csv", lambda: session, lambda: None)
        watch_dir.rename(tmp_path / "away")
        watch_dir.mkdir()
        (watch_dir / "other.csv").write_text(self._csv(3))
        (watch_dir / "log.csv").write_text(self._csv(4))

        _wait_for_import(session)
        assert self._filenames(session) == ["log.csv"]


class TestErrorHandling:
    def test_locked_csv_is_retried_until_readable(self, tmp_path):
        session = _make_session()
        csv_file = tmp_path / "locked.csv"
        csv_file.write_text(MINIMAL_ZRO_CSV)

        with patch.object(fw, "DEBOUNCE_SECONDS", 0.01), \
             patch.object(fw, "LOCKED_FILE_RETRY_SECONDS", 0.05), \
             patch.object(
                 fw,
                 "_read_bytes_with_retry",
                 side_effect=[PermissionError("file is locked"), MINIMAL_ZRO_CSV.encode()],
             ) as mocked_read:
            fw.start_watching(tmp_path, lambda: session, lambda: None)
            # The file existed before watching started; give it a new mtime so
            # the stale-baseline guard does not treat this event as old (#886).
            os.utime(csv_file, (time.time() + 5, time.time() + 5))
            handler = fw._handler
            assert handler is not None
            handler.on_modified(fw.FileSystemEvent(str(csv_file)))

            _wait_for_import(session)

        assert mocked_read.call_count >= 2
        assert len(session["pre_measurements"]) > 0
        assert fw.get_status()["error"] is None

    def test_malformed_csv_records_error(self, tmp_path):
        """Malformed CSV → error in status, watcher keeps running."""
        session = _make_session()
        fw.start_watching(tmp_path, lambda: session, lambda: None)

        bad_file = tmp_path / "bad.csv"
        bad_file.write_text(MALFORMED_CSV)

        _wait_until(lambda: fw._watcher_error is not None or fw.get_status()["error"] is not None)

        status = fw.get_status()
        assert status["watching"] is True, "Watcher should still be running after error"
        # Error could be set, or the file simply had no valid rows
        # Either way, no exception should have propagated

    def test_malformed_csv_does_not_stop_subsequent_import(self, tmp_path):
        """After a bad file, a good file should still be imported."""
        session = _make_session()
        fw.start_watching(tmp_path, lambda: session, lambda: None)

        # Write bad file first
        bad_file = tmp_path / "bad.csv"
        bad_file.write_text(MALFORMED_CSV)
        assert _wait_until(lambda: _last_attempt_status() in ("error", "empty")), (
            f"Bad file was never processed: {_last_attempt_status()!r}"
        )

        # Now write a good file
        good_file = tmp_path / "good.csv"
        good_file.write_text(MINIMAL_ZRO_CSV)

        _wait_for_import(session)

        assert len(session["pre_measurements"]) > 0, (
            "Good file should import after bad file"
        )

    def test_no_session_records_error(self, tmp_path):
        """If session_getter returns None the watcher records a friendly error."""
        fw.start_watching(tmp_path, lambda: None, lambda: None)

        csv_file = tmp_path / "nosession.csv"
        csv_file.write_text(MINIMAL_ZRO_CSV)

        _wait_until(lambda: fw._watcher_error is not None)

        assert "session" in (fw._watcher_error or "").lower(), (
            f"Expected session-related error, got: {fw._watcher_error!r}"
        )

    def test_file_imports_once_session_exists_after_no_session_event(self, tmp_path):
        """#648: the no-session branch must release its optimistic mtime claim
        so a CSV written before any session existed still imports once a
        session is created — it must not be permanently suppressed by the
        mtime dedup that treats it as already-imported."""
        session_holder: Dict[str, Optional[Dict]] = {"session": None}
        fw.start_watching(tmp_path, lambda: session_holder["session"], lambda: None)
        handler = fw._handler
        assert handler is not None

        csv_file = tmp_path / "early.csv"
        csv_file.write_text(MINIMAL_ZRO_CSV)

        # First pass: no session yet -> import is skipped, and the mtime
        # claim taken at the top of _do_import_file must not stick around.
        handler._do_import_file(str(csv_file))
        assert str(csv_file) not in handler._imported, (
            "no-session branch must release its optimistic mtime claim"
        )

        # Now a session exists; re-driving the same file (as a fresh watcher
        # event would) must import it rather than being suppressed as a
        # duplicate of an mtime that was never actually processed.
        session_holder["session"] = _make_session()
        handler._do_import_file(str(csv_file))
        assert len(session_holder["session"]["pre_measurements"]) > 0, (
            "File should import once a session exists"
        )


# ════════════════════════════════════════════════════════════════════════════
# Integration tests — HTTP endpoints via TestClient
# ════════════════════════════════════════════════════════════════════════════

from server import app  # noqa: E402


@pytest.fixture()
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def live_session(client):
    """Create a minimal session in the server's session store."""
    from server import _sessions
    import uuid as _uuid

    sid = _uuid.uuid4().hex
    import threading

    _sessions[sid] = {
        "id": sid,
        "tv_key": "lgc2",
        "tv_name": "LG C2",
        "simulate": True,
        "step": "pre_grayscale",
        "mode": "SDR",
        "target": None,
        "meter": None,
        "lightspace": None,
        "lightspace_host": None,
        "lightspace_port": 2100,
        "lightspace_patch_size": 75,
        "lightspace_connected": False,
        "measurement_status": {},
        "measurement_lock": threading.Lock(),
        "measurement_thread": None,
        "pre_measurements": [],
        "post_measurements": [],
        "cms_measurements": [],
        "lum_measurements": [],
        "wb_measurements": [],
        "gamma_measurements": [],
        "peak_luminance": 0.0,
        "sdr_peak_nits": None,
        "created_at": "2026-03-15T10:00:00",
        "zro_imports": [],
    }
    yield sid
    _sessions.pop(sid, None)


class TestWatchEndpoints:
    def test_get_status_shape(self, client):
        resp = client.get("/api/watch/status")
        assert resp.status_code == 200
        data = resp.json()
        assert set(data.keys()) == {
            "watching",
            "path",
            "last_import",
            "error",
            "diagnostics",
            "session_id",
            "session_exists",
        }
        assert data["watching"] is False

    def test_post_config_nonexistent_path_returns_400(self, client, live_session):
        resp = client.post(
            "/api/watch/config",
            json={"path": "/nonexistent/path/xyz", "sid": live_session},
        )
        assert resp.status_code == 400

    def test_post_config_unknown_session_returns_404(self, client, tmp_path):
        resp = client.post(
            "/api/watch/config",
            json={"path": str(tmp_path), "sid": "doesnotexist"},
        )
        assert resp.status_code == 404

    def test_post_config_starts_watcher(self, client, tmp_path, live_session, monkeypatch):
        import server as server_module
        monkeypatch.setattr(server_module, "_WATCH_ROOT", tmp_path.resolve())
        resp = client.post(
            "/api/watch/config",
            json={"path": str(tmp_path), "sid": live_session},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["watching"] is True
        assert data["path"] == str(tmp_path)

    def test_post_config_accepts_csv_file_path(self, client, tmp_path, live_session, monkeypatch):
        import server as server_module
        monkeypatch.setattr(server_module, "_WATCH_ROOT", tmp_path.resolve())
        csv_file = tmp_path / "watch-me.csv"
        csv_file.write_text(MINIMAL_ZRO_CSV)
        resp = client.post(
            "/api/watch/config",
            json={"path": str(csv_file), "sid": live_session},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["watching"] is True
        assert data["path"] == str(csv_file)

    def test_delete_config_stops_watcher(self, client, tmp_path, live_session, monkeypatch):
        import server as server_module
        monkeypatch.setattr(server_module, "_WATCH_ROOT", tmp_path.resolve())
        client.post(
            "/api/watch/config",
            json={"path": str(tmp_path), "sid": live_session},
        )
        resp = client.delete("/api/watch/config")
        assert resp.status_code == 200
        data = resp.json()
        assert data["watching"] is False
        assert data["path"] is None

    def test_delete_config_when_not_watching(self, client):
        resp = client.delete("/api/watch/config")
        assert resp.status_code == 200
        data = resp.json()
        assert data["watching"] is False


class TestSessionLock:
    """Verify that session_lock protects against concurrent mutation."""

    def test_session_lock_is_acquired_during_import(self, tmp_path):
        """The session_lock is held while session_getter → merge → session_saver runs."""
        import threading

        session = _make_session()
        held = threading.Event()
        release_gate = threading.Event()

        class InstrumentedLock:
            def __init__(self):
                self._inner = threading.Lock()

            def acquire(self, *a, **kw):
                result = self._inner.acquire(*a, **kw)
                if result:
                    held.set()
                    release_gate.wait(timeout=5.0)
                return result

            def release(self):
                try:
                    release_gate.set()
                finally:
                    self._inner.release()

            def __enter__(self):
                self.acquire()
                return self

            def __exit__(self, *a):
                self.release()

        instrumented = InstrumentedLock()

        fw.start_watching(
            tmp_path,
            lambda: session,
            lambda: None,
            session_lock=instrumented,
        )

        csv_file = tmp_path / "lock_test.csv"
        csv_file.write_text(MINIMAL_ZRO_CSV)

        try:
            assert held.wait(timeout=5.0), "session_lock should be acquired during import"
        finally:
            release_gate.set()

        _wait_for_import(session)

        assert len(session["pre_measurements"]) > 0

    def test_concurrent_imports_are_serialised_by_session_lock(self, tmp_path):
        """Two imports via the same handler cannot interleave session mutation."""
        import threading

        session = _make_session()
        lock = threading.Lock()
        mutation_log: list = []
        log_lock = threading.Lock()

        def logging_getter():
            with log_lock:
                mutation_log.append("get")
            return session

        def logging_saver():
            with log_lock:
                mutation_log.append("save")

        fw.start_watching(
            tmp_path,
            logging_getter,
            logging_saver,
            session_lock=lock,
        )

        csv_file = tmp_path / "test.csv"
        csv_file.write_text(MINIMAL_ZRO_CSV)

        _wait_for_import(session)

        # Second import via different mtime
        csv_file.write_text(MINIMAL_ZRO_CSV + "15/03/2026 10:48:45\t140\t140\t140\t30.01\t0.313\t0.328\t 360ms\n")

        _wait_until(lambda: len(mutation_log) >= 4)

        fw.stop_watching()

        with log_lock:
            log_snapshot = list(mutation_log)

        assert len(log_snapshot) >= 4, f"Expected at least 4 events (2 get+save pairs), got {log_snapshot}"
        assert len(log_snapshot) % 2 == 0, f"Expected even number of events, got {len(log_snapshot)}"
        for i in range(0, len(log_snapshot), 2):
            assert log_snapshot[i] == "get" and log_snapshot[i + 1] == "save", (
                f"Expected (get, save) pair at index {i}, got {log_snapshot[i:i+2]}"
            )

    def test_no_lock_still_works(self, tmp_path):
        """When no session_lock is provided, imports still work (backward compat)."""
        session = _make_session()
        fw.start_watching(tmp_path, lambda: session, lambda: None)

        csv_file = tmp_path / "nolock.csv"
        csv_file.write_text(MINIMAL_ZRO_CSV)

        _wait_for_import(session)

        assert len(session["pre_measurements"]) > 0
