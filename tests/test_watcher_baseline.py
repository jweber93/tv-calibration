"""#886: stale OS events for files present before start must not import them."""

from __future__ import annotations

import os

from watchdog.events import FileModifiedEvent

import calibrator.file_watcher as fw


def test_stale_event_for_unchanged_baseline_file_is_ignored(tmp_path):
    csv_file = tmp_path / "old.csv"
    csv_file.write_text("Date and time\tR\tG\tB\tY\tx\ty\tmsec\n", encoding="utf-8")
    old_mtime = os.path.getmtime(csv_file)

    scheduled = []
    handler = fw._ZROHandler(lambda: None, lambda: None)
    handler._baseline = {os.path.abspath(str(csv_file)): old_mtime}
    handler._schedule_timer = lambda path, delay: scheduled.append((path, delay))

    handler.on_modified(FileModifiedEvent(str(csv_file)))
    assert scheduled == [], "an unchanged pre-existing file must not be scheduled"

    os.utime(csv_file, (old_mtime + 5, old_mtime + 5))
    handler.on_modified(FileModifiedEvent(str(csv_file)))
    assert scheduled == [(str(csv_file), fw.DEBOUNCE_SECONDS)]
