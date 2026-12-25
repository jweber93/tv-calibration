"""Tests for calibrator/session.py deserialization and thread-safety."""

import os
import threading
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from calibrator import Measurement
from calibrator.session import (
    SessionStore,
    _latest_contiguous,
    deserialize_session,
    deserialize_measurement,
    grayscale_levels_for_ramp,
    measurement_time_bounds,
    parse_measurement_timestamp,
    serialize_session,
)


class TestDeserializeMeasurement:
    def test_valid_measurement(self):
        data = {
            "label": "White (100%)",
            "stimulus_rgb": [1.0, 1.0, 1.0],
            "X": 100.0,
            "Y": 100.0,
            "Z": 100.0,
            "x": 0.3127,
            "y": 0.3290,
        }
        m = deserialize_measurement(data)
        assert m.label == "White (100%)"
        assert m.stimulus_rgb == (1.0, 1.0, 1.0)
        assert m.X == 100.0
        assert m.Y == 100.0
        assert m.Z == 100.0

    def test_missing_all_fields_returns_defaults(self):
        data = {}
        m = deserialize_measurement(data)
        assert m.label == ""
        assert m.X == 0.0
        assert m.Y == 0.0
        assert m.Z == 0.0
        assert m.stimulus_rgb == (255, 255, 255)

    def test_partial_fields(self):
        data = {"label": "Red", "stimulus_rgb": [1.0, 0.0, 0.0]}
        m = deserialize_measurement(data)
        assert m.label == "Red"
        assert m.stimulus_rgb == (1.0, 0.0, 0.0)
        assert m.X == 0.0
        assert m.Y == 0.0
        assert m.Z == 0.0


class TestDeserializeSession:
    def test_valid_session(self):
        data = {
            "id": "test-123",
            "tv_key": "u8g",
            "tv_name": "Hisense U8G",
            "step": "baseline",
            "mode": "SDR",
            "sdr_peak_nits": 1000.0,
            "pre_measurements": [],
            "wb_measurements": [],
            "gamma_measurements": [],
            "cms_measurements": [],
            "post_measurements": [],
            "lum_measurements": [],
        }
        sess = deserialize_session(data)
        assert sess["id"] == "test-123"
        assert sess["tv_key"] == "u8g"
        assert sess["mode"] == "SDR"
        assert sess["sdr_peak_nits"] == 1000.0

    def test_corrupted_json_missing_id(self):
        data = {
            "tv_key": "u8g",
            "tv_name": "Hisense U8G",
            "step": "baseline",
        }
        with pytest.raises(ValueError, match="missing required field"):
            deserialize_session(data)

    def test_corrupted_json_missing_tv_key(self):
        data = {
            "id": "test-123",
            "tv_name": "Hisense U8G",
            "step": "baseline",
        }
        with pytest.raises(ValueError, match="missing required field"):
            deserialize_session(data)

    def test_corrupted_json_missing_step(self):
        data = {
            "id": "test-123",
            "tv_key": "u8g",
            "tv_name": "Hisense U8G",
        }
        with pytest.raises(ValueError, match="missing required field"):
            deserialize_session(data)

    def test_invalid_mode_type(self):
        data = {
            "id": "test-123",
            "tv_key": "u8g",
            "tv_name": "Hisense U8G",
            "step": "baseline",
            "mode": 12345,
            "sdr_peak_nits": 1000.0,
            "pre_measurements": [],
            "wb_measurements": [],
            "gamma_measurements": [],
            "cms_measurements": [],
            "post_measurements": [],
            "lum_measurements": [],
        }
        with pytest.raises(ValueError, match="invalid mode"):
            deserialize_session(data)

    def test_invalid_measurements_not_list(self):
        data = {
            "id": "test-123",
            "tv_key": "u8g",
            "tv_name": "Hisense U8G",
            "step": "baseline",
            "mode": "SDR",
            "sdr_peak_nits": 1000.0,
            "pre_measurements": "not a list",
            "wb_measurements": [],
            "gamma_measurements": [],
            "cms_measurements": [],
            "post_measurements": [],
            "lum_measurements": [],
        }
        with pytest.raises(ValueError):
            deserialize_session(data)

    def test_corrupted_measurement_in_list_uses_defaults(self):
        data = {
            "id": "test-123",
            "tv_key": "u8g",
            "tv_name": "Hisense U8G",
            "step": "baseline",
            "mode": "SDR",
            "sdr_peak_nits": 1000.0,
            "pre_measurements": [{"label": "invalid", "stimulus_rgb": [1.0, 1.0, 1.0]}],
            "wb_measurements": [],
            "gamma_measurements": [],
            "cms_measurements": [],
            "post_measurements": [],
            "lum_measurements": [],
        }
        sess = deserialize_session(data)
        assert len(sess["pre_measurements"]) == 1
        m = sess["pre_measurements"][0]
        assert m.label == "invalid"
        assert m.X == 0.0
        assert m.Y == 0.0

    def test_empty_list_measurements(self):
        data = {
            "id": "test-123",
            "tv_key": "u8g",
            "tv_name": "Hisense U8G",
            "step": "baseline",
            "mode": "SDR",
            "pre_measurements": [],
            "wb_measurements": [],
            "gamma_measurements": [],
            "cms_measurements": [],
            "post_measurements": [],
            "lum_measurements": [],
        }
        sess = deserialize_session(data)
        assert sess["pre_measurements"] == []
        assert sess["wb_measurements"] == []

    def test_missing_measurements_keys(self):
        data = {
            "id": "test-123",
            "tv_key": "u8g",
            "tv_name": "Hisense U8G",
            "step": "baseline",
        }
        sess = deserialize_session(data)
        assert sess["pre_measurements"] == []
        assert sess["wb_measurements"] == []


class TestSessionStoreThreadSafety:
    """Verify that SessionStore serializes concurrent access to self.sessions."""

    @pytest.fixture
    def store(self, tmp_path):
        return SessionStore(
            session_dir_getter=lambda: tmp_path,
            ttl_getter=lambda: timedelta(days=7),
            watched_session_id_getter=lambda: None,
        )

    def test_concurrent_create_and_get(self, store):
        """create_session and get should not corrupt state under concurrent access."""
        errors = []

        def create_sessions(n):
            for _ in range(n):
                try:
                    s = store.create_session("u8g")
                    store.get(s["id"])
                except Exception as e:
                    errors.append(e)

        threads = [threading.Thread(target=create_sessions, args=(50,)) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors, f"Errors during concurrent access: {errors}"
        # Every session created should be retrievable
        assert len(store.sessions) == 400

    def test_concurrent_get_and_evict(self, store):
        """get() calling evict_expired_sessions() must not race with manual eviction."""
        # Seed with sessions that will expire
        store.create_session("u8g")
        store.create_session("u8g")

        barrier = threading.Barrier(2)
        errors = []

        def getter():
            try:
                barrier.wait()
                for _ in range(100):
                    for sid in list(store.sessions.keys()):
                        try:
                            store.get(sid)
                        except Exception:
                            pass  # 404 is fine if evicted
            except Exception as e:
                errors.append(e)

        def evictor():
            try:
                barrier.wait()
                for _ in range(100):
                    store.evict_expired_sessions()
            except Exception as e:
                errors.append(e)

        t1 = threading.Thread(target=getter)
        t2 = threading.Thread(target=evictor)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        assert not errors, f"Errors during concurrent get/evict: {errors}"

    def test_concurrent_delete_and_get(self, store):
        """delete() must not race with get() causing dict-modify-during-iteration."""
        for _ in range(50):
            store.create_session("u8g")

        sids = list(store.sessions.keys())
        errors = []

        def deleter():
            try:
                for sid in sids[:25]:
                    store.delete(sid)
            except Exception as e:
                errors.append(e)

        def getter():
            try:
                for sid in sids[25:]:
                    try:
                        store.get(sid)
                    except Exception:
                        pass
            except Exception as e:
                errors.append(e)

        t1 = threading.Thread(target=deleter)
        t2 = threading.Thread(target=getter)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        assert not errors, f"Errors during concurrent delete/get: {errors}"
        assert len(store.sessions) == 25

    def test_rlock_is_reentrant(self, store):
        """RLock must allow nested acquisition (e.g. get -> evict_expired_sessions)."""
        store.create_session("u8g")
        # get() calls evict_expired_sessions() internally — should not deadlock
        session = store.get(list(store.sessions.keys())[0])
        assert session is not None


class TestSaveSessionAtomicWrite:
    """#642: save_session must write atomically (tmp + replace), never in place."""

    @pytest.fixture
    def store(self, tmp_path):
        return SessionStore(
            session_dir_getter=lambda: tmp_path,
            ttl_getter=lambda: timedelta(days=7),
            watched_session_id_getter=lambda: None,
        )

    def test_no_tmp_file_left_behind_on_success(self, store, tmp_path):
        result = store.create_session("u8g")
        sid = result["id"]
        store.save_session(sid)

        path = tmp_path / f"{sid}.json"
        tmp = tmp_path / f"{sid}.json.tmp"
        assert path.exists()
        assert not tmp.exists()

    def test_failed_write_leaves_prior_version_intact(self, store, tmp_path, monkeypatch):
        """A failure while writing the .tmp file must not touch the real file —
        os.replace only swaps in a fully-written temp file, so a save_session
        that dies mid-write leaves the previously-persisted version readable
        rather than a truncated/corrupt file."""
        result = store.create_session("u8g")
        sid = result["id"]
        store.save_session(sid)
        path = tmp_path / f"{sid}.json"
        original_contents = path.read_text()

        def _boom(fd):
            raise OSError("disk full")

        monkeypatch.setattr(os, "fsync", _boom)
        store.sessions[sid]["step"] = "white_balance"
        store.save_session(sid)  # logs and swallows the OSError internally

        # The real file must be untouched by the aborted write, and the
        # unique tmp file must be cleaned up.
        assert path.read_text() == original_contents
        assert list(tmp_path.glob("*.tmp")) == []

    def test_save_session_uses_fsync(self, store, tmp_path, monkeypatch):
        """#691: both the file and its directory are fsynced."""
        sid = store.create_session("u8g")["id"]
        calls = []
        real_fsync = os.fsync
        monkeypatch.setattr(os, "fsync", lambda fd: (calls.append(fd), real_fsync(fd))[1])
        store.save_session(sid)
        assert len(calls) == 2  # file, then directory


class TestRepassCeilingBehavior:
    """Test that repass ceiling advances session to report step."""

    @pytest.fixture
    def store(self, tmp_path):
        return SessionStore(
            session_dir_getter=lambda: tmp_path,
            ttl_getter=lambda: timedelta(days=7),
            watched_session_id_getter=lambda: None,
        )

    def test_repatch_ceiling_advances_to_report(self, store):
        """When repatch max passes exceeded, session["step"] should be "report"."""
        result = store.create_session("u8g")
        sid = result["id"]
        session = store.get(sid)
        
        # Set up session in a measurement step (e.g., color_tuner)
        session["step"] = "color_tuner"
        session["mode"] = "SDR"
        session["target"] = MagicMock()
        store.save_session(sid)
        
        # Simulate exceeding repatch limit by calling repass with repatch action
        # multiple times (REPATCH_MAX_PASSES = 3)
        for _ in range(4):
            session = store.repass(sid, "repatch", reason="test")
        
        # After exceeding limit, session should be at report step
        assert session["step"] == "report", "Repatch ceiling should advance to report step"
        assert session["repass_decision"]["action"] == "ceiling"

    def test_ceiling_action_sets_decision_without_repatch_count(self, store):
        """Explicit ceiling action should set repass_decision without incrementing count."""
        result = store.create_session("u8g")
        sid = result["id"]
        session = store.get(sid)
        
        session["step"] = "color_tuner"
        session["mode"] = "SDR"
        session["target"] = MagicMock()
        store.save_session(sid)
        
        # Direct ceiling action
        session = store.repass(sid, "ceiling", reason="hardware limit")
        
        # Should set decision but NOT advance step (ceiling doesn't auto-advance)
        assert session["repass_decision"]["action"] == "ceiling"
        assert session["step"] == "color_tuner", "Direct ceiling should not auto-advance step"


class TestSerializeDeserializeRoundTrip:
    """Serialize → deserialize round-trip preserves all keys."""

    def _minimal_session(self) -> dict:
        return {
            "id": "sid-001",
            "tv_key": "u8g",
            "tv_name": "Hisense U8G",
            "step": "report",
            "mode": "SDR",
            "gamma_workflow": "quick",
            "signal_range": "full",
            "code_scale": "8bit",
            "lightspace_tier": "free",
            "pattern_generator": "dogegen",
            "grayscale_ramp_steps": 11,
            "sdr_peak_nits": None,
            "pre_measurements": [],
            "post_measurements": [],
            "wb_measurements": [],
            "lum_measurements": [],
            "gamma_measurements": [],
            "cms_measurements": [],
            "peak_luminance": 500.0,
            "created_at": "2026-01-01T00:00:00+00:00",
            "last_accessed_at": "2026-01-01T00:00:00+00:00",
            "zro_imports": [],
            "llm_config": {"endpoint": "", "model": "", "temperature": 0.2, "timeout": 30.0},
        }

    def test_round_trip_preserves_tv_settings(self):
        session = self._minimal_session()
        session["tv_settings"] = {
            "two_point_wb": {"offset_r": 1, "offset_g": 2, "offset_b": 3},
            "multipoint_wb": {},
            "cms_sliders": {"red_hue": 0},
        }
        serialized = serialize_session(session)
        deserialized = deserialize_session(serialized)
        assert deserialized["tv_settings"] == session["tv_settings"]

    def test_round_trip_preserves_history_fingerprint(self):
        session = self._minimal_session()
        session["_history_fingerprint"] = "abc123"
        serialized = serialize_session(session)
        deserialized = deserialize_session(serialized)
        assert deserialized["_history_fingerprint"] == "abc123"

    def test_legacy_history_recorded_boolean_does_not_leak(self):
        # Pre-#725 sessions stored a boolean _history_recorded; it must not
        # resurrect as a fingerprint (which would suppress the one refresh).
        session = self._minimal_session()
        session["_history_recorded"] = True
        serialized = serialize_session(session)
        deserialized = deserialize_session(serialized)
        assert deserialized.get("_history_fingerprint") is None

    def test_round_trip_preserves_repass_decision(self):
        session = self._minimal_session()
        session["repass_decision"] = {
            "action": "ceiling",
            "reason": "Exceeded max repasses",
            "timestamp": "2026-01-01T00:00:00+00:00",
        }
        serialized = serialize_session(session)
        deserialized = deserialize_session(serialized)
        assert deserialized["repass_decision"] == session["repass_decision"]

    def test_round_trip_defaults_when_missing(self):
        session = self._minimal_session()
        serialized = serialize_session(session)
        deserialized = deserialize_session(serialized)
        assert deserialized["tv_settings"] == {}
        assert deserialized["_history_fingerprint"] is None
        assert deserialized["repass_decision"] == {}


class TestSessionCodeScalePin:
    """An explicit code_scale survives later re-derivation (#639)."""

    @pytest.fixture
    def store(self, tmp_path):
        return SessionStore(
            session_dir_getter=lambda: tmp_path,
            ttl_getter=lambda: timedelta(days=7),
            watched_session_id_getter=lambda: None,
        )

    def test_pinned_code_scale_survives_mode_selection(self, store):
        sid = store.create_session("u8g")["id"]
        store.set_code_scale(sid, "10bit")
        session = store.select_mode(sid, "SDR")
        assert session["code_scale"] == "10bit"

    def test_unpinned_sdr_mode_stays_8bit(self, store):
        sid = store.create_session("u8g")["id"]
        session = store.select_mode(sid, "SDR")
        assert session["code_scale"] == "8bit"

    def test_unpinned_hdr10_mode_auto_bumps_to_10bit(self, store):
        sid = store.create_session("u8g")["id"]
        session = store.select_mode(sid, "HDR10")
        assert session["code_scale"] == "10bit"

    def test_pinned_code_scale_survives_signal_range_change(self, store):
        sid = store.create_session("u8g")["id"]
        store.set_code_scale(sid, "10bit")
        session = store.set_signal_range(sid, "limited")
        assert session["code_scale"] == "10bit"

    def test_pinned_code_scale_survives_pattern_generator_change(self, store):
        sid = store.create_session("u8g")["id"]
        store.set_code_scale(sid, "10bit")
        session = store.set_pattern_generator(sid, "lightspace_connect")
        assert session["code_scale"] == "10bit"

    def test_serialize_round_trip_preserves_pin(self, store):
        sid = store.create_session("u8g")["id"]
        store.set_code_scale(sid, "10bit")
        session = store.get(sid)
        assert session["code_scale_explicit"] is True
        restored = deserialize_session(serialize_session(session))
        assert restored["code_scale"] == "10bit"
        assert restored["code_scale_explicit"] is True


class TestModeChangeDiscardsStaleMeasurements:
    """#722: switching the picture mode must discard the old mode's data."""

    @pytest.fixture
    def store(self, tmp_path):
        return SessionStore(
            session_dir_getter=lambda: tmp_path,
            ttl_getter=lambda: timedelta(days=7),
            watched_session_id_getter=lambda: None,
        )

    def _sdr_session_with_ramp(self, store):
        sid = store.create_session("u8g")["id"]
        store.select_mode(sid, "SDR", sdr_peak_nits=100)
        store.confirm_prepared(sid)
        levels = grayscale_levels_for_ramp(11)
        store.sessions[sid]["pre_measurements"] = [
            Measurement(x=0.3127, y=0.3290, Y=float(pct), label=f"{pct}%")
            for pct in levels
        ]
        store.sessions[sid]["peak_luminance"] = 100.0
        store.sessions[sid]["repass_count"] = 1
        store.sessions[sid]["repass_phase_counts"] = {"pre_grayscale": 1}
        store.sessions[sid]["llm_adjustment_rounds"] = [{"round": 1}]
        store.sessions[sid]["repass_decision"] = {"action": "ceiling"}
        return sid

    def test_mode_change_clears_old_mode_data(self, store):
        sid = self._sdr_session_with_ramp(store)
        store.jump_to_step(sid, 0)
        store.select_mode(sid, "HDR10")
        s = store.get(sid)
        assert s["mode"] == "HDR10"
        for bucket in (
            "pre_measurements",
            "post_measurements",
            "wb_measurements",
            "lum_measurements",
            "gamma_measurements",
            "cms_measurements",
        ):
            assert s[bucket] == [], f"{bucket} kept stale SDR data"
        assert s["peak_luminance"] == 0.0
        assert s["repass_count"] == 0
        assert s["repass_phase_counts"] == {}
        assert s["llm_adjustment_rounds"] == []
        assert s["repass_decision"] == {}
        # the gate must now refuse to advance without fresh HDR readings
        store.confirm_prepared(sid)
        with pytest.raises(HTTPException) as exc:
            store.next_step(sid, 10.0)
        assert exc.value.status_code == 400

    def test_reselect_same_mode_keeps_data(self, store):
        sid = self._sdr_session_with_ramp(store)
        store.jump_to_step(sid, 0)
        store.select_mode(sid, "SDR", sdr_peak_nits=100)
        s = store.get(sid)
        assert s["mode"] == "SDR"
        assert len(s["pre_measurements"]) == len(grayscale_levels_for_ramp(11))
        assert s["peak_luminance"] == 100.0
        assert s["repass_count"] == 1

    def test_rejected_peak_leaves_mode_unchanged(self, store):
        # #722 review: the SDR peak range check must run before the new mode
        # is committed, or a rejected request leaves the session graded as SDR.
        sid = self._sdr_session_with_ramp(store)
        store.jump_to_step(sid, 0)
        store.select_mode(sid, "HDR10")
        store.jump_to_step(sid, 0)
        with pytest.raises(HTTPException) as exc:
            store.select_mode(sid, "SDR", sdr_peak_nits=500)
        assert exc.value.status_code == 400
        assert store.get(sid)["mode"] == "HDR10"

    def test_mode_change_clears_tv_settings(self, store):
        # #722 review: slider values typed for the old mode must not be
        # recorded under the new mode's history entry.
        sid = self._sdr_session_with_ramp(store)
        store.sessions[sid]["tv_settings"] = {"two_point_wb": {"r_gain": 7}}
        store.jump_to_step(sid, 0)
        store.select_mode(sid, "HDR10")
        assert store.get(sid)["tv_settings"] == {}


class TestMeasurementTimestampNormalization:
    """#721: mixed naive local and offset-aware timestamps compare cleanly."""

    def test_parse_measurement_timestamp_variants(self):
        naive = datetime(2026, 4, 19, 14, 30, 0)
        assert parse_measurement_timestamp(naive.isoformat()) == naive

        utc_equiv = naive.astimezone(timezone.utc)
        parsed_utc = parse_measurement_timestamp(utc_equiv.isoformat())
        assert parsed_utc == naive
        assert parsed_utc.tzinfo is None

        z_str = utc_equiv.isoformat().replace("+00:00", "Z")
        assert parse_measurement_timestamp(z_str) == naive

        plus2 = naive.astimezone(timezone(timedelta(hours=2)))
        assert parse_measurement_timestamp(plus2.isoformat()) == naive

        assert parse_measurement_timestamp(None) is None
        assert parse_measurement_timestamp("") is None
        assert parse_measurement_timestamp("not-a-timestamp") is None

    def test_latest_contiguous_handles_mixed_naive_and_aware(self):
        base = datetime(2026, 4, 19, 14, 30, 0)
        old = Measurement(timestamp=(base - timedelta(minutes=10)).isoformat(), label="old")
        m1 = Measurement(timestamp=base.isoformat(), label="m1")
        m2 = Measurement(
            timestamp=(base + timedelta(seconds=5)).astimezone(timezone.utc).isoformat(),
            label="m2",
        )
        m3 = Measurement(
            timestamp=(base + timedelta(seconds=10)).astimezone(timezone(timedelta(hours=-5))).isoformat(),
            label="m3",
        )
        run = _latest_contiguous([old, m1, m2, m3], stop_on_out_of_order=True)
        assert [m.label for m in run] == ["m1", "m2", "m3"]

    def test_latest_contiguous_stops_on_out_of_order_across_naive_and_aware(self):
        base = datetime(2026, 4, 19, 14, 30, 0)
        later_naive = Measurement(
            timestamp=(base + timedelta(seconds=30)).isoformat(), label="later"
        )
        earlier_aware = Measurement(
            timestamp=base.astimezone(timezone.utc).isoformat(), label="earlier"
        )
        run = _latest_contiguous([later_naive, earlier_aware], stop_on_out_of_order=True)
        assert [m.label for m in run] == ["earlier"]

    def test_measurement_time_bounds_compares_mixed_timestamps_chronologically(self):
        base = datetime(2026, 4, 19, 14, 30, 0)
        # An offset +05:00 string starts with a later local wall-clock hour (e.g. 19:30)
        # even though it represents an earlier instant than base + 10s.
        earlier_offset = (base - timedelta(seconds=5)).astimezone(
            timezone(timedelta(hours=5))
        ).isoformat()
        later_naive = (base + timedelta(seconds=10)).isoformat()
        bounds = measurement_time_bounds(
            {"gamma_measurements": [{"timestamp": later_naive}, {"timestamp": earlier_offset}]}
        )
        assert bounds["measurement_start"] == earlier_offset
        assert bounds["measurement_end"] == later_naive

    def test_measurement_time_bounds_unparseable_fallback(self):
        bounds = measurement_time_bounds(
            {"gamma_measurements": [{"timestamp": "b-raw"}, {"timestamp": "a-raw"}]}
        )
        assert bounds["measurement_start"] == "a-raw"
        assert bounds["measurement_end"] == "b-raw"
