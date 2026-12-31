"""Tests for calibrator/session.py deserialization and thread-safety."""

import os
import threading
from dataclasses import replace as dc_replace
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from calcore.eotf import pq_eotf
from calibrator import HDR10_TARGET, Measurement, SDR_TARGET
from calibrator.guidance import (
    FINE_GAMMA_TRACKING_LEVELS,
    GAMMA_TRACKING_LEVELS,
    gamma_recommendations,
    gamma_target_for_measurement,
    preset_gamma_control_plan,
    per_point_gamma_control_plan,
)
from calibrator.session import (
    SessionStore,
    _latest_contiguous,
    deserialize_session,
    deserialize_measurement,
    grayscale_levels_for_ramp,
    latest_gamma_pass,
    m_to_dict,
    measurement_time_bounds,
    parse_measurement_timestamp,
    serialize_session,
    session_view,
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

    def test_failed_save_sets_transient_warning_cleared_on_success(
        self, store, tmp_path, monkeypatch
    ):
        """#878: a failed save surfaces a transient warning until the next save succeeds."""
        import json

        from calibrator import session as session_mod

        sid = store.create_session("u8g")["id"]
        store.save_session(sid)
        path = tmp_path / f"{sid}.json"

        def _boom(_path, _payload):
            raise OSError("disk full")

        with monkeypatch.context() as mp:
            mp.setattr(session_mod, "atomic_write_text", _boom)
            store.save_session(sid)

        view = session_mod.session_view(store.get(sid))
        assert any("not saved" in w.lower() for w in view["warnings"])

        # Writes work again on the next save: warning clears and was never persisted.
        store.save_session(sid)

        assert session_mod.session_view(store.get(sid))["warnings"] == []
        disk = json.loads(path.read_text())
        assert "save_failed_warning" not in disk
        assert disk["session_warnings"] == []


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
        store.select_mode(sid, "HDR10")
        # Pin 8bit against HDR10 + Dogegen + Full (which recommends 10bit).
        store.set_code_scale(sid, "8bit")
        store.set_signal_range(sid, "limited")
        session = store.set_signal_range(sid, "full")
        assert session["code_scale"] == "8bit"
        assert session["code_scale_explicit"] is True

    def test_pinned_10bit_rejects_limited_signal_range(self, store):
        """#698: set_signal_range('limited') must enforce the 10-bit Full-range invariant."""
        sid = store.create_session("u8g")["id"]
        store.set_code_scale(sid, "10bit")
        with pytest.raises(HTTPException) as exc_info:
            store.set_signal_range(sid, "limited")
        assert exc_info.value.status_code == 400
        session = store.get(sid)
        assert session["signal_range"] == "full"
        assert session["code_scale"] == "10bit"
        assert session["code_scale_explicit"] is True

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


class TestLatestGammaPassSelection:
    """#699: quick gamma pass over 5%-step data selects nearest patch and evaluates real stimulus."""

    @staticmethod
    def _perfect_sdr_measurement(
        code: int,
        second: int,
        *,
        peak_nits: float = 100.0,
        gamma: float = 2.2,
        signal_range: str = "full",
        code_scale: str = "8bit",
        label: str = "",
    ) -> Measurement:
        if signal_range == "full" and code_scale == "10bit":
            norm = code / 1023.0
        elif signal_range == "full":
            norm = code / 255.0
        else:
            norm = max(0.0, min(1.0, (code - 16) / (235 - 16)))
        y_nits = peak_nits * (norm ** gamma)
        x, y = 0.3127, 0.3290
        return Measurement(
            x=x,
            y=y,
            Y=y_nits,
            X=x / y * y_nits if y_nits > 0 else 0.0,
            Z=(1 - x - y) / y * y_nits if y_nits > 0 else 0.0,
            label=label or f"{round(norm * 100)}% Gray",
            stimulus_rgb=(code, code, code),
            timestamp=f"2026-04-19T12:00:{second:02d}",
        )

    def _five_percent_ramp(
        self,
        *,
        peak_nits: float = 100.0,
        signal_range: str = "full",
        code_scale: str = "8bit",
        include_endpoints: bool = False,
        reverse: bool = False,
    ):
        pcts = list(range(0, 101, 5)) if include_endpoints else list(range(5, 100, 5))
        if reverse:
            pcts = list(reversed(pcts))
        measurements = []
        for idx, pct in enumerate(pcts):
            if signal_range == "full" and code_scale == "10bit":
                code = round(pct / 100.0 * 1023)
            elif signal_range == "full":
                code = round(pct / 100.0 * 255)
            else:
                code = round(16 + pct / 100.0 * (235 - 16))
            measurements.append(
                self._perfect_sdr_measurement(
                    code,
                    idx,
                    peak_nits=peak_nits,
                    signal_range=signal_range,
                    code_scale=code_scale,
                    label=f"Gamma {pct}%",
                )
            )
        return measurements

    def test_quick_gamma_over_five_percent_ramp_selects_nearest_codes(self):
        """#699: 5%-step full-range 8-bit ramp + (20,40,60,80) picks 51/102/153/204 and gamma ≈ 2.2."""
        target = dc_replace(SDR_TARGET, peak_luminance_nits=100.0, gamma=2.2)
        meas = self._five_percent_ramp(peak_nits=100.0, signal_range="full", code_scale="8bit")

        selected = latest_gamma_pass(meas, GAMMA_TRACKING_LEVELS, "full", "8bit")

        assert [m.stimulus_rgb[0] for m in selected] == [51, 102, 153, 204]
        assert [m.label for m in selected] == [
            "Gamma 20%",
            "Gamma 40%",
            "Gamma 60%",
            "Gamma 80%",
        ]
        scored = [m_to_dict(m, target, "full", "8bit") for m in selected]
        for item in scored:
            assert item["effective_gamma"] == pytest.approx(2.2, abs=0.01)
            assert item["delta_e"] < 0.1

    def test_quick_gamma_over_descending_five_percent_ramp_selects_nearest_codes(self):
        meas = self._five_percent_ramp(
            peak_nits=100.0, signal_range="full", code_scale="8bit", reverse=True
        )
        selected = latest_gamma_pass(meas, GAMMA_TRACKING_LEVELS, "full", "8bit")
        assert [m.stimulus_rgb[0] for m in selected] == [51, 102, 153, 204]

    def test_quick_gamma_limited_8bit_and_full_10bit_select_nearest_codes(self):
        lim_meas = self._five_percent_ramp(
            peak_nits=100.0, signal_range="limited", code_scale="8bit"
        )
        lim_selected = latest_gamma_pass(lim_meas, GAMMA_TRACKING_LEVELS, "limited", "8bit")
        assert [m.stimulus_rgb[0] for m in lim_selected] == [60, 104, 147, 191]

        bit10_meas = self._five_percent_ramp(
            peak_nits=100.0, signal_range="full", code_scale="10bit"
        )
        bit10_selected = latest_gamma_pass(bit10_meas, GAMMA_TRACKING_LEVELS, "full", "10bit")
        assert [m.stimulus_rgb[0] for m in bit10_selected] == [205, 409, 614, 818]

    def test_latest_gamma_pass_ties_prefer_later_measurement(self):
        # Exact same code repeated later in the same pass -> later wins.
        first = self._perfect_sdr_measurement(51, 0, peak_nits=100.0)
        later = dc_replace(self._perfect_sdr_measurement(51, 5, peak_nits=100.0), Y=3.1)
        selected = latest_gamma_pass([first, later], (20,), "full", "8bit")
        assert len(selected) == 1
        assert selected[0].Y == 3.1

        # Equidistant off-target codes (14.9% and 25.1%, both 5.1% from 20%) -> later wins.
        low_tie = self._perfect_sdr_measurement(38, 0, peak_nits=100.0)
        high_tie = self._perfect_sdr_measurement(64, 5, peak_nits=100.0)
        tie_selected = latest_gamma_pass([low_tie, high_tie], (20,), "full", "8bit")
        assert len(tie_selected) == 1
        assert tie_selected[0].stimulus_rgb[0] == 64

    def test_off_nominal_relabeled_gamma_evaluates_real_stimulus(self):
        """Even if only 25/45/65/85% are present and snapped to 20/40/60/80%,
        ΔE, effective_gamma, and guidance plans evaluate the patch's real stimulus."""
        target = dc_replace(SDR_TARGET, peak_luminance_nits=100.0, gamma=2.2)
        off_codes = [64, 115, 166, 217]  # 25.1%, 45.1%, 65.1%, 85.1%
        meas = [
            self._perfect_sdr_measurement(c, idx, peak_nits=100.0)
            for idx, c in enumerate(off_codes)
        ]

        selected = latest_gamma_pass(meas, GAMMA_TRACKING_LEVELS, "full", "8bit")
        assert [m.stimulus_rgb[0] for m in selected] == off_codes
        assert [m.label for m in selected] == [
            "Gamma 20%",
            "Gamma 40%",
            "Gamma 60%",
            "Gamma 80%",
        ]

        scored = [m_to_dict(m, target, "full", "8bit") for m in selected]
        for item, expected_pct in zip(scored, [25.1, 45.1, 65.1, 85.1]):
            assert item["stimulus_pct"] == expected_pct
            assert item["effective_gamma"] == pytest.approx(2.2, abs=0.01)
            assert item["delta_e"] < 0.2

        u8g_plan = per_point_gamma_control_plan(
            selected, 2.2, 100.0, "full", "8bit", GAMMA_TRACKING_LEVELS
        )
        assert [p["control"] for p in u8g_plan] == ["20%", "40%", "60%", "80%"]
        assert all(p["direction"] == "hold" for p in u8g_plan)
        assert all(p["effective_gamma"] == pytest.approx(2.2, abs=0.01) for p in u8g_plan)

        preset_plan = preset_gamma_control_plan(
            selected, 2.2, 100.0, "full", "8bit", GAMMA_TRACKING_LEVELS
        )
        assert preset_plan[0]["direction"] == "hold"

        recs = gamma_recommendations(
            selected, 2.2, 100.0, "u8g", "quick", "full", "8bit", GAMMA_TRACKING_LEVELS
        )
        joined = " ".join(recs).lower()
        assert "close" in joined
        assert "too bright" not in joined
        assert "too dark" not in joined

    def test_fine_gamma_over_21_step_ramp_ignores_black_and_white_endpoints(self):
        """0% black and 100% white in a 21-step ramp must not overwrite 5%/95%."""
        ramp = self._five_percent_ramp(
            peak_nits=100.0, signal_range="full", code_scale="8bit", include_endpoints=True
        )
        assert gamma_target_for_measurement(ramp[0], FINE_GAMMA_TRACKING_LEVELS, "full", "8bit") is None
        assert gamma_target_for_measurement(ramp[-1], FINE_GAMMA_TRACKING_LEVELS, "full", "8bit") is None

        selected = latest_gamma_pass(ramp, FINE_GAMMA_TRACKING_LEVELS, "full", "8bit")
        assert len(selected) == len(FINE_GAMMA_TRACKING_LEVELS)
        assert selected[0].stimulus_rgb[0] == round(0.05 * 255)
        assert selected[-1].stimulus_rgb[0] == round(0.95 * 255)

    def test_session_view_quick_gamma_over_five_percent_ramp_passes_end_to_end(self):
        """Switching from fine to quick over a 5%-step ramp scores 20/40/60/80 accurately."""
        session = deserialize_session(
            {
                "id": "gamma-699",
                "tv_key": "u8g",
                "tv_name": "Hisense U8G",
                "step": "gamma",
                "mode": "SDR",
                "sdr_peak_nits": 100.0,
                "signal_range": "full",
                "code_scale": "8bit",
                "gamma_workflow": "quick",
                "peak_luminance": 100.0,
            }
        )
        session["gamma_measurements"] = self._five_percent_ramp(
            peak_nits=100.0, signal_range="full", code_scale="8bit", include_endpoints=True
        )

        view = session_view(session)
        gamma_data = view["gamma_data"]
        assert [m["stimulus_rgb"][0] for m in gamma_data["measurements"]] == [51, 102, 153, 204]
        assert all(
            m["effective_gamma"] == pytest.approx(2.2, abs=0.01) and m["delta_e"] < 0.1
            for m in gamma_data["measurements"]
        )
        assert [p["control"] for p in gamma_data["control_plan"]] == ["20%", "40%", "60%", "80%"]
        assert all(p["direction"] == "hold" for p in gamma_data["control_plan"])
        assert view["quality_gates"]["gamma"]["passed"] is True

    def test_off_nominal_pq_patch_uses_real_stimulus_for_knee_and_tracking(self):
        """75% PQ (~983 nits) snapped to Gamma 80% on a 1000-nit panel is below the knee."""
        code_75 = round(0.75 * 1023)
        y_on_target = pq_eotf(0.75)
        m_on = Measurement(
            x=0.3127,
            y=0.3290,
            Y=y_on_target,
            X=0.3127 / 0.3290 * y_on_target,
            Z=(1 - 0.3127 - 0.3290) / 0.3290 * y_on_target,
            label="Gamma 80%",
            stimulus_rgb=(code_75, code_75, code_75),
            timestamp="2026-04-19T12:00:00",
        )
        scored = m_to_dict(m_on, HDR10_TARGET, "full", "10bit")
        assert scored["stimulus_pct"] == 75.0
        assert scored["effective_gamma"] == pytest.approx(1.0, abs=0.01)
        assert scored["delta_e"] < 0.2

        # Half reference luminance at 75% is genuinely too dark (below the 1000-nit knee)
        # and must emit "up" rather than being suppressed as an above-knee 80% patch.
        m_dark = dc_replace(m_on, Y=y_on_target * 0.5)
        plan = per_point_gamma_control_plan(
            [m_dark], 0.0, 1000.0, "full", "10bit", GAMMA_TRACKING_LEVELS, "PQ (ST.2084)"
        )
        assert len(plan) == 1
        assert plan[0]["control"] == "80%"
        assert plan[0]["direction"] == "up"

    def test_empty_stimulus_rgb_skipped_in_pass_and_falls_back_in_guidance(self):
        empty_rgb = Measurement(
            x=0.3127,
            y=0.3290,
            Y=100.0 * (0.20 ** 2.2),
            label="Gamma 20%",
            stimulus_rgb=(),
            timestamp="2026-04-19T12:00:00",
        )
        assert latest_gamma_pass([empty_rgb], GAMMA_TRACKING_LEVELS, "full", "8bit") == []
        plan = per_point_gamma_control_plan(
            [empty_rgb], 2.2, 100.0, "full", "8bit", GAMMA_TRACKING_LEVELS
        )
        assert len(plan) == 1
        assert plan[0]["control"] == "20%"
        assert plan[0]["direction"] == "hold"
