"""#725: history must reflect a re-measured panel, not just the first report fetch."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import calibrator.file_watcher as fw
from calibrator.history import (
    load_baseline,
    load_history,
    load_report_snapshot,
    record_session,
)
from server import app, _sessions


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    _sessions.clear()
    fw.stop_watching()
    monkeypatch.setattr(fw, "DEBOUNCE_SECONDS", 0.05)
    monkeypatch.setattr(fw, "FILE_READ_RETRY_DELAY", 0.01)
    yield
    fw.stop_watching()
    _sessions.clear()


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def _history_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("TVCAL_HISTORY_DIR", str(tmp_path / "hist"))


def _make_zro_csv(rows, date="03/15/2026"):
    header = "Date and time\tR\tG\tB\tY\tx\ty\tmsec"
    lines = [header]
    for i, (r, g, b, Y, x, y) in enumerate(rows):
        ts = f"{date} 10:00:{i:02d}"
        lines.append(f"{ts}\t{r}\t{g}\t{b}\t{Y:.2f}\t{x:.4f}\t{y:.4f}\t50")
    return "\n".join(lines)


def _grayscale_rows(peak_nits):
    rows = []
    for pct in range(0, 101, 10):
        # Full-range codes: sessions default to signal_range="full" (#735).
        v = round(pct / 100 * 255)
        Y = 0.02 if pct == 0 else peak_nits * pct / 100
        rows.append((v, v, v, Y, 0.3127, 0.3290))
    return rows


def _upload_csv(client, sid, rows, name="test.csv", date="03/15/2026"):
    csv_str = _make_zro_csv(rows, date=date)
    return client.post(
        f"/api/session/{sid}/import/zro",
        files={"file": (name, csv_str.encode(), "text/csv")},
    )


def _drive_to_report(client, sid, post_peak):
    """Drive a fresh session through the nine-step flow to the report step."""
    assert client.post(f"/api/session/{sid}/mode", json={"mode": "SDR", "sdr_peak_nits": 140}).status_code == 200
    assert client.post(f"/api/session/{sid}/prepared").status_code == 200

    pre = _upload_csv(client, sid, _grayscale_rows(140), name="pre_gray.csv")
    assert pre.status_code == 200
    assert len(_sessions[sid]["pre_measurements"]) == 11

    assert client.post(f"/api/session/{sid}/next").json()["step"] == "luminance"
    assert _upload_csv(client, sid, [(235, 235, 235, 138.0, 0.3127, 0.3290)], name="luminance.csv").status_code == 200

    assert client.post(f"/api/session/{sid}/next").json()["step"] == "white_balance"
    assert _upload_csv(
        client, sid,
        [(188, 188, 188, 90.0, 0.3175, 0.3335), (71, 71, 71, 29.0, 0.3095, 0.3255)],
        name="wb.csv",
    ).status_code == 200

    assert client.post(f"/api/session/{sid}/next").json()["step"] == "gamma"
    assert _upload_csv(
        client, sid,
        [
            (47, 47, 47, 8.5, 0.3127, 0.3290),
            (94, 94, 94, 29.0, 0.3127, 0.3290),
            (141, 141, 141, 62.0, 0.3127, 0.3290),
            (188, 188, 188, 104.0, 0.3127, 0.3290),
        ],
        name="gamma.csv",
    ).status_code == 200

    assert client.post(f"/api/session/{sid}/next").json()["step"] == "color_tuner"
    assert _upload_csv(
        client, sid,
        [
            (235, 0, 0, 29.5, 0.6400, 0.3300),
            (0, 235, 0, 99.9, 0.3000, 0.6000),
            (0, 0, 235, 10.7, 0.1500, 0.0600),
            (0, 235, 235, 110.0, 0.2250, 0.3290),
            (235, 0, 235, 40.2, 0.3210, 0.1540),
            (235, 235, 0, 129.0, 0.4190, 0.5050),
        ],
        name="cms.csv",
    ).status_code == 200

    assert client.post(f"/api/session/{sid}/next").json()["step"] == "post_grayscale"
    assert _upload_csv(client, sid, _grayscale_rows(post_peak), name="post_gray.csv").status_code == 200

    assert client.post(f"/api/session/{sid}/next").json()["step"] == "report"


class TestHistoryReflectsRemeasurement:
    def test_reimport_updates_history_row_and_baseline(self, client):
        sid = client.post("/api/session", json={"tv_key": "u8g"}).json()["id"]
        _drive_to_report(client, sid, post_peak=138)

        report1 = client.get(f"/api/session/{sid}/report").json()
        entries = load_history("u8g", limit=100)
        assert len(entries) == 1
        assert entries[0]["post_grayscale_avg_de"] == report1["post_cal"]["avg_de"]

        # Go back, re-import a better post-cal ramp, return to the report.
        assert client.post(f"/api/session/{sid}/prev").json()["step"] == "post_grayscale"
        assert _upload_csv(client, sid, _grayscale_rows(120), name="post_gray_v2.csv", date="03/16/2026").status_code == 200
        assert client.post(f"/api/session/{sid}/next").json()["step"] == "report"

        report2 = client.get(f"/api/session/{sid}/report").json()
        assert report2["post_cal"]["avg_de"] != report1["post_cal"]["avg_de"], "test setup: ramps must differ"

        entries = load_history("u8g", limit=100)
        assert len(entries) == 1, "re-recording must upsert, not duplicate"
        assert entries[0]["post_grayscale_avg_de"] == report2["post_cal"]["avg_de"]

        # First-ever session: the baseline points at this session, so it too
        # must carry the corrected numbers.
        baseline = load_baseline("u8g")
        assert baseline is not None
        assert baseline["post_grayscale_avg_de"] == report2["post_cal"]["avg_de"]

    def test_third_get_without_changes_leaves_history_file_alone(self, client):
        sid = client.post("/api/session", json={"tv_key": "u8g"}).json()["id"]
        _drive_to_report(client, sid, post_peak=138)

        client.get(f"/api/session/{sid}/report")
        entries = load_history("u8g", limit=100)
        assert len(entries) == 1
        date_before = entries[0]["date"]

        client.get(f"/api/session/{sid}/report")
        entries_after = load_history("u8g", limit=100)
        assert len(entries_after) == 1
        assert entries_after[0]["date"] == date_before, "an unchanged report must not rewrite history"

    def test_legacy_boolean_recorded_flag_allows_one_refresh(self, client):
        sid = client.post("/api/session", json={"tv_key": "u8g"}).json()["id"]
        _drive_to_report(client, sid, post_peak=138)

        report1 = client.get(f"/api/session/{sid}/report").json()

        # Simulate a session recorded by pre-fingerprint code: the old boolean
        # flag is set and no fingerprint exists.
        session = _sessions[sid]
        session.pop("_history_fingerprint", None)
        session["_history_recorded"] = True

        client.get(f"/api/session/{sid}/report")
        entries = load_history("u8g", limit=100)
        assert len(entries) == 1
        assert entries[0]["post_grayscale_avg_de"] == report1["post_cal"]["avg_de"]
        assert "_history_fingerprint" in session


class TestBaselineStaysWithItsMode:
    """#725 review finding 1: a second mode's report must not steal the
    baseline from the first mode's session."""

    def test_hdr10_report_does_not_overwrite_sdr_baseline(self):
        record_session("u8g", "sid-1", "SDR", {"post_cal": {"avg_de": 1.0}})
        assert load_baseline("u8g")["mode"] == "SDR"

        record_session("u8g", "sid-1", "HDR10", {"post_cal": {"avg_de": 9.0}})

        baseline = load_baseline("u8g")
        assert baseline["mode"] == "SDR"
        assert baseline["post_grayscale_avg_de"] == 1.0
        # Both modes keep their own history rows.
        modes = [e["mode"] for e in load_history("u8g", limit=10)]
        assert modes == ["HDR10", "SDR"]


class TestSnapshotFailureDoesNotBlockBaseline:
    def test_unserializable_snapshot_still_writes_baseline(self):
        report = {"post_cal": {"avg_de": 1.0}, "extra": object()}
        record_session("u8g", "sid-snap", "SDR", report)
        baseline = load_baseline("u8g")
        assert baseline is not None
        assert baseline["session_id"] == "sid-snap"
        assert load_report_snapshot("sid-snap", "SDR") is None


class TestUnchangedReRecordKeepsOldDate:
    """#725 review finding 2: a legacy row re-saved with identical numbers
    must keep its original calibration date, in history and baseline."""

    def test_identical_metrics_keep_old_date(self):
        report = {"post_cal": {"avg_de": 2.5}, "peak_luminance": 120.0}
        record_session("u8g", "sid-1", "SDR", report)

        # Backdate the row and baseline, as a pre-PR save would look.
        old_date = "2026-03-15T00:00:00+00:00"
        hist = Path(os.environ["TVCAL_HISTORY_DIR"]) / "u8g"
        rows = [
            json.loads(line)
            for line in (hist / "sessions.jsonl").read_text().splitlines()
            if line.strip()
        ]
        rows[0]["date"] = old_date
        (hist / "sessions.jsonl").write_text(
            "\n".join(json.dumps(r) for r in rows) + "\n"
        )
        baseline = json.loads((hist / "baseline.json").read_text())
        baseline["date"] = old_date
        (hist / "baseline.json").write_text(json.dumps(baseline, indent=2))

        # The one legacy re-save: no number changed, so the date must not move.
        record_session("u8g", "sid-1", "SDR", report)
        assert load_history("u8g", limit=10)[0]["date"] == old_date
        assert load_baseline("u8g")["date"] == old_date

        # A genuinely changed measurement still refreshes the date.
        record_session("u8g", "sid-1", "SDR", {"post_cal": {"avg_de": 3.5}})
        assert load_history("u8g", limit=10)[0]["date"] != old_date

class TestHistoryReadFailureIsNotDataLoss:
    """#876: a failed history read must not look like an empty history."""

    def test_record_session_raises_and_keeps_file_on_read_error(self, monkeypatch):
        record_session("u8g", "sid-1", "SDR", {"post_cal": {"avg_de": 1.0}})
        record_session("u8g", "sid-2", "SDR", {"post_cal": {"avg_de": 2.0}})
        path = Path(os.environ["TVCAL_HISTORY_DIR"]) / "u8g" / "sessions.jsonl"
        before = path.read_bytes()
        real_open = open

        def failing_open(file, *args, **kwargs):
            mode = args[0] if args else kwargs.get("mode", "r")
            if Path(file).resolve() == path.resolve() and "r" in mode:
                raise OSError("permission denied")
            return real_open(file, *args, **kwargs)

        monkeypatch.setattr("builtins.open", failing_open)
        with pytest.raises(OSError):
            record_session("u8g", "sid-3", "SDR", {"post_cal": {"avg_de": 3.0}})
        assert path.read_bytes() == before

    def test_report_stays_200_when_history_read_fails(self, client, monkeypatch):
        record_session("u8g", "old", "SDR", {"post_cal": {"avg_de": 1.0}})
        sid = client.post("/api/session", json={"tv_key": "u8g"}).json()["id"]
        _drive_to_report(client, sid, post_peak=138)
        path = Path(os.environ["TVCAL_HISTORY_DIR"]) / "u8g" / "sessions.jsonl"
        before = path.read_bytes()
        real_open = open

        def failing_open(file, *args, **kwargs):
            mode = args[0] if args else kwargs.get("mode", "r")
            if Path(file).resolve() == path.resolve() and "r" in mode:
                raise OSError("permission denied")
            return real_open(file, *args, **kwargs)

        monkeypatch.setattr("builtins.open", failing_open)
        resp = client.get(f"/api/session/{sid}/report")
        assert resp.status_code == 200
        assert path.read_bytes() == before
