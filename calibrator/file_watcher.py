"""
Background file watcher for automatic ZRO CSV import.

Watches a configured directory for new or modified ``.csv`` files and
auto-imports them into the active calibration session via the same
``parse_zro_csv`` / ``SessionStore`` import pipeline used by the manual
upload endpoint.

Usage (from server.py)::

    from calibrator.file_watcher import start_watching, stop_watching, get_status

    start_watching(
        path="/Volumes/ZRO-exports",
        session_getter=lambda: _sessions.get(sid),
        session_saver=lambda: _save_session(sid),
        measurement_deserializer=_deserialize_measurement,
        grayscale_level_count=len(GRAYSCALE_LEVELS),
    )
"""

from __future__ import annotations

import contextlib
import logging
import os
import queue
import threading
import time
from dataclasses import replace
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Set, Tuple

from watchdog.events import FileModifiedEvent, FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from .zro_import import ZROImportResult, parse_zro_csv


def _read_bytes_with_retry(path: str) -> bytes:
    """
    Read file bytes, retrying on PermissionError.

    ZRO on Windows often holds an exclusive lock on the CSV while flushing.
    The debounce reduces the window, but a short retry loop handles the
    remaining cases without failing the whole import.
    """
    last_exc: Exception = OSError("no attempts made")
    for attempt in range(FILE_READ_RETRIES):
        try:
            with open(path, "rb") as fh:
                return fh.read()
        except PermissionError as exc:
            last_exc = exc
            if attempt < FILE_READ_RETRIES - 1:
                time.sleep(FILE_READ_RETRY_DELAY)
    raise last_exc


logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Tuneable constants
# ---------------------------------------------------------------------------

DEBOUNCE_SECONDS: float = 2.5
"""Wait this long after the last write event before importing the file."""

FILE_READ_RETRIES: int = 5
FILE_READ_RETRY_DELAY: float = 0.5
"""Retry parameters when the file is locked by ZRO (common on Windows)."""

LOCKED_FILE_RETRY_SECONDS: float = 1.0
"""Retry this quickly when the CSV is still exclusively locked by ZRO."""

WATCH_CHECK_SECONDS: float = 1.0
"""How often to check that the watched directory is still the one being watched."""

_DEFAULT_GRAYSCALE_LEVELS = list(range(0, 101, 10))  # 11 levels: 0–100 in steps of 10

# ---------------------------------------------------------------------------
# Shared singleton state
# ---------------------------------------------------------------------------

# Per-client queues for SSE consumers.
_subscribers: List[queue.Queue] = []
_sub_lock = threading.Lock()

# Lock protecting the mutable singleton fields below.
_lock = threading.Lock()

_observer: Optional["_SupervisedObserver"] = None
_handler: Optional["_ZROHandler"] = None
_watching_path: Optional[str] = None
_last_import: Optional[Dict] = None
_watcher_error: Optional[str] = None
_last_watch_event: Optional[Dict] = None
_last_attempt: Optional[Dict] = None


# ---------------------------------------------------------------------------
# Internal event handler
# ---------------------------------------------------------------------------


class _ZROHandler(FileSystemEventHandler):
    """
    Watchdog event handler that debounces CSV writes and dispatches imports.

    Each file gets its own debounce timer.  When the timer fires the file is
    imported once; subsequent fires for the same (path, mtime) pair are
    silently skipped.
    """

    def __init__(
        self,
        session_getter: Callable[[], Optional[Dict]],
        session_saver: Callable[[], None],
        measurement_deserializer: Optional[Callable[[Dict], object]] = None,
        grayscale_level_count: int = 11,
        watched_file: Optional[str] = None,
        post_import_hook: Optional[Callable[[Dict], None]] = None,
        session_lock: Optional[threading.RLock] = None,
    ) -> None:
        super().__init__()
        self._session_getter = session_getter
        self._session_saver = session_saver
        self._measurement_deserializer = measurement_deserializer
        self._watched_file = os.path.abspath(watched_file) if watched_file else None
        self._post_import_hook = post_import_hook
        self._session_lock = session_lock if session_lock is not None else contextlib.nullcontext()

        # path → timer
        self._timers: Dict[str, threading.Timer] = {}
        # path → mtime already imported
        self._imported: Dict[str, float] = {}
        # path → mtime present before watching started (stale OS events)
        self._baseline: Dict[str, float] = {}
        # paths currently being imported (prevents concurrent timers)
        self._importing: Set[str] = set()
        # paths that received a write event while an import was in-flight
        self._dirty: Set[str] = set()
        self._timer_lock = threading.Lock()
        self._stopped = False

    # ── watchdog callbacks ────────────────────────────────────────────────

    def on_created(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._schedule(event.src_path)

    def on_modified(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._schedule(event.src_path)

    def set_baseline(self, baseline: Dict[str, float]) -> None:
        """Remember pre-start files so stale OS events do not import them."""
        self._baseline = dict(baseline)

    def catch_up(self, current: Dict[str, float], baseline: Dict[str, float]) -> None:
        """Schedule CSVs in *current* that are neither in *baseline* nor imported.

        Both map path to mtime. Used after the watch was down, when no events
        were delivered for files written in the meantime.
        """
        with self._timer_lock:
            imported = dict(self._imported)
        for path, mtime in current.items():
            if mtime not in (baseline.get(path), imported.get(path)):
                self.on_modified(FileModifiedEvent(path))

    # ── internal helpers ─────────────────────────────────────────────────

    def _schedule(self, src_path: str) -> None:
        """(Re-)schedule a debounced import for *src_path*."""
        if not src_path.lower().endswith(".csv"):
            return
        if self._watched_file and os.path.abspath(src_path) != self._watched_file:
            return

        baseline_mtime = self._baseline.get(os.path.abspath(src_path))
        if baseline_mtime is not None:
            try:
                if os.path.getmtime(src_path) == baseline_mtime:
                    return
            except OSError:
                pass

        with _lock:
            global _last_watch_event
            _last_watch_event = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "file": os.path.basename(src_path),
                "path": os.path.abspath(src_path),
                "event": "modified",
            }

        self._schedule_timer(src_path, DEBOUNCE_SECONDS)

    def _start_timer_locked(self, src_path: str, delay_seconds: float) -> None:
        """Cancel any pending timer for *src_path* and start a new one.

        Caller must hold ``self._timer_lock``.
        """
        existing = self._timers.get(src_path)
        if existing is not None:
            existing.cancel()

        timer = threading.Timer(delay_seconds, self._import_file, args=(src_path,))
        timer.daemon = True
        self._timers[src_path] = timer
        timer.start()

    def _schedule_timer(self, src_path: str, delay_seconds: float) -> None:
        """(Re-)schedule an import timer for *src_path* after *delay_seconds*."""
        with self._timer_lock:
            if self._stopped:
                return
            # Defer scheduling if an import is already in-flight for this path
            # (prevents concurrent timers, #267), but mark it dirty so a
            # debounced re-check runs once the in-flight import finishes (#736).
            if src_path in self._importing:
                self._dirty.add(src_path)
                return
            self._start_timer_locked(src_path, delay_seconds)

    def stop(self) -> None:
        """Cancel any pending import timers."""
        with self._timer_lock:
            self._stopped = True
            timers = list(self._timers.values())
            self._timers.clear()
            self._dirty.clear()
        for timer in timers:
            timer.cancel()

    def _import_file(self, src_path: str) -> None:
        """Called by the debounce timer — run the actual import."""
        with self._timer_lock:
            if self._stopped:
                return
            self._timers.pop(src_path, None)
            self._importing.add(src_path)

        retry_delay: Optional[float] = None
        try:
            retry_delay = self._do_import_file(src_path)
        finally:
            with self._timer_lock:
                self._importing.discard(src_path)
                was_dirty = src_path in self._dirty
                self._dirty.discard(src_path)
                if not self._stopped:
                    if retry_delay is not None:
                        self._start_timer_locked(src_path, retry_delay)
                    elif was_dirty:
                        self._start_timer_locked(src_path, DEBOUNCE_SECONDS)

    def _do_import_file(self, src_path: str) -> Optional[float]:
        """Inner import logic — called from ``_import_file`` under the ``_importing`` guard.

        Split out so ``_import_file`` can wrap this in ``try/finally`` and
        guarantee ``_importing.discard(src_path)`` and any dirty/retry
        rescheduling under ``_timer_lock`` on every exit path. Returns a retry
        delay in seconds when the file is locked and should be retried quickly,
        or ``None`` otherwise. Calling this directly would bypass the cleanup.
        """
        global _last_import, _watcher_error, _last_attempt

        # ── mtime dedup ───────────────────────────────────────────────────
        try:
            mtime = os.path.getmtime(src_path)
        except OSError as exc:
            if isinstance(exc, PermissionError):
                msg = f"Permission denied accessing {src_path}, may be locked by another process"
                logger.info(msg)
                with _lock:
                    _watcher_error = msg
                    _last_attempt = _attempt(src_path, "locked", str(exc))
                return LOCKED_FILE_RETRY_SECONDS
            logger.warning("OSError accessing mtime for %s: %s", src_path, exc)
            with _lock:
                _last_attempt = _attempt(src_path, "error", str(exc))
            return

        with self._timer_lock:
            if self._imported.get(src_path) == mtime:
                logger.debug("Skipping already-imported %s (mtime unchanged)", src_path)
                with _lock:
                    _last_attempt = _attempt(
                        src_path,
                        "skipped",
                        "File mtime is unchanged; duplicate import suppressed.",
                    )
                return
            # Claim this mtime immediately so a concurrent timer for the same
            # file sees it as already handled and exits early.
            self._imported[src_path] = mtime

        with _lock:
            _last_attempt = _attempt(
                src_path,
                "reading",
                "Attempting to read and parse watched CSV.",
            )

        # ── parse ─────────────────────────────────────────────────────────
        # Read bytes first so we can retry if ZRO still holds a write lock.
        try:
            contents = _read_bytes_with_retry(src_path)
            result: ZROImportResult = parse_zro_csv(contents)
        except PermissionError as exc:
            msg = f"Waiting for ZRO to release lock on {src_path}: {exc}"
            logger.info(msg)
            with _lock:
                _watcher_error = msg
                _last_attempt = _attempt(src_path, "locked", str(exc))
            # Release the optimistic claim so the retry timer can proceed.
            with self._timer_lock:
                self._imported.pop(src_path, None)
            return LOCKED_FILE_RETRY_SECONDS
        except Exception as exc:
            msg = f"ZRO parse error for {src_path}: {exc}"
            logger.warning(msg)
            with _lock:
                _watcher_error = msg
                _last_attempt = _attempt(src_path, "error", str(exc))
            if isinstance(exc, OSError):
                # The file was never read (the share dropped, say), so release
                # the claim: catch_up() must be able to import it later.
                with self._timer_lock:
                    self._imported.pop(src_path, None)
            return

        if result.total_rows == 0:
            with _lock:
                _watcher_error = f"No valid rows in {src_path}"
                _last_attempt = _attempt(
                    src_path,
                    "empty",
                    "No valid measurement rows were found in the watched CSV.",
                )
            return

        # ── session lookup & merge (under session lock) ──────────────────
        with self._session_lock:
            session = self._session_getter()
            if session is None:
                with _lock:
                    _watcher_error = "No active session — import skipped"
                    _last_attempt = _attempt(
                        src_path,
                        "no_session",
                        "No active calibration session was available for import.",
                    )
                # Release the optimistic claim: nothing was actually imported,
                # so a session created later must be able to re-trigger this
                # file rather than have it suppressed by the mtime dedup.
                with self._timer_lock:
                    self._imported.pop(src_path, None)
                return

            # ── merge ─────────────────────────────────────────────────────
            # Recontextualize before bucketing so the watch-folder path decodes
            # code values with the session's real signal range / code scale.
            # Without this, a 10-bit full-range ramp (HDR10/Dogegen) falls
            # through the 8-bit heuristic in stimulus_pct_from_code_value for
            # any code value <= 255 and gets mislabeled (e.g. a 20% patch
            # filed as "WB Gain (80% gray)"). The manual upload path
            # (SessionStore.import_zro_bytes) has always done this; the watcher
            # path diverged (#657).
            #
            # Imported inside the method: session.py imports this module at
            # load time, so a module-level import here would be circular.
            from .session import (
                bucket_map_for_session_step,
                grayscale_levels_for_ramp,
                merge_grayscale_measurements,
                recontextualize_import_result,
                set_grayscale_bucket,
                warnings_for_session_step,
            )

            result = recontextualize_import_result(
                result,
                session.get("signal_range", "full"),
                session.get("code_scale", "8bit"),
            )
            bucket_map = bucket_map_for_session_step(result, session.get("step"))
            step_warnings = warnings_for_session_step(result, session.get("step"))

            counts: Dict[str, int] = {}
            date_updates = 0
            deser = self._measurement_deserializer
            gray_levels = grayscale_levels_for_ramp(
                session.get("grayscale_ramp_steps", 11)
            )
            signal_range = session.get("signal_range", "auto")
            code_scale = session.get("code_scale", "8bit")
            for key, meas_dicts in bucket_map.items():
                if key in ("pre_measurements", "post_measurements"):
                    candidate_measurements = [
                        deser(d) if deser is not None else d for d in meas_dicts
                    ]
                    if not candidate_measurements:
                        continue
                    existing = session.setdefault(key, [])
                    merged_measurements, did_merge = merge_grayscale_measurements(
                        existing,
                        candidate_measurements,
                        gray_levels,
                        signal_range=signal_range,
                        code_scale=code_scale,
                        already_merged=key in (session.get("merged_grayscale_buckets") or ()),
                    )
                    existing_signatures = [
                        _measurement_signature(measurement)
                        for measurement in existing
                    ]
                    merged_signatures = [
                        _measurement_signature(measurement)
                        for measurement in merged_measurements
                    ]
                    if merged_signatures != existing_signatures:
                        set_grayscale_bucket(
                            session, key, merged_measurements, did_merge
                        )
                        counts[key] = len(candidate_measurements)
                    continue

                measurements = session.setdefault(key, [])
                existing_signatures = {
                    _measurement_signature(measurement)
                    for measurement in measurements
                }
                appended = 0
                for d in meas_dicts:
                    measurement = deser(d) if deser is not None else d
                    was_appended, _, date_updated = _merge_measurement(
                        measurements,
                        measurement,
                        existing_signatures,
                        date_order_settled=result.date_order_settled,
                    )
                    if date_updated:
                        date_updates += 1
                    if was_appended:
                        appended += 1
                if appended:
                    counts[key] = appended

            if not counts and not date_updates:
                with _lock:
                    _last_attempt = _attempt(
                        src_path,
                        "no_new_rows",
                        "Watched CSV changed, but it only contained rows already imported for this session.",
                    )
                    _watcher_error = None
                with self._timer_lock:
                    self._imported[src_path] = mtime
                return

            # Update peak luminance if white was measured.
            if counts.get("lum_measurements"):
                latest_lum = session["lum_measurements"][-1]
                latest_y = latest_lum["Y"] if isinstance(latest_lum, dict) else latest_lum.Y
                session["peak_luminance"] = round(latest_y, 2)

            now = datetime.now(timezone.utc).isoformat()

            # Record import metadata on the session.
            measurement_timestamps = []
            for measurements in bucket_map.values():
                for measurement in measurements:
                    ts = measurement.get("timestamp")
                    if ts:
                        measurement_timestamps.append(ts)
            import_meta: Dict = {
                "filename": os.path.basename(src_path),
                "timestamp": now,
                "total_rows": result.total_rows,
                "sessions_detected": result.sessions_detected,
                "colour_sessions": result.colour_sessions,
                "grayscale_sessions": result.grayscale_sessions,
                "session_breaks": result.session_breaks,
                "abl_warnings": step_warnings,
                "import_warnings": result.import_warnings,
                "unknown_rows": result.unknown_rows,
                "buckets_populated": counts,
                "measurement_start": min(measurement_timestamps)
                if measurement_timestamps
                else None,
                "measurement_end": max(measurement_timestamps)
                if measurement_timestamps
                else None,
                "auto_import": True,
            }
            session.setdefault("zro_imports", []).append(import_meta)

            # Save.
            try:
                self._session_saver()
            except Exception as exc:
                logger.warning("Could not save session after auto-import: %s", exc)

        # Mark imported.
        with self._timer_lock:
            self._imported[src_path] = mtime

        # ── emit SSE event ────────────────────────────────────────────────
        event_payload = {
            "type": "import",
            "file": os.path.basename(src_path),
            "timestamp": now,
            "buckets": counts,
            "abl_warnings": step_warnings,
            "import_warnings": result.import_warnings,
            "total_rows": result.total_rows,
            "measurement_start": import_meta["measurement_start"],
            "measurement_end": import_meta["measurement_end"],
        }

        with _lock:
            _last_import = {
                "file": os.path.basename(src_path),
                "timestamp": now,
                "buckets": counts,
                "abl_warnings": step_warnings,
                "import_warnings": result.import_warnings,
                "measurement_start": import_meta["measurement_start"],
                "measurement_end": import_meta["measurement_end"],
            }
            _last_attempt = _attempt(
                src_path,
                "imported",
                f"Imported {result.total_rows} rows into {len(counts)} bucket(s).",
                now,
            )
            _watcher_error = None

        _broadcast_event(event_payload)
        logger.info(
            "Auto-imported %s (%d rows, %d buckets)",
            src_path,
            result.total_rows,
            len(counts),
        )

        if self._post_import_hook is not None:
            try:
                self._post_import_hook(session)
            except Exception as exc:
                logger.warning("post_import_hook raised: %s", exc)


def _scan_csvs(directory: str) -> Dict[str, float]:
    """Return path → mtime for every CSV file directly inside *directory*."""
    found: Dict[str, float] = {}
    with os.scandir(directory) as entries:
        for entry in entries:
            # A file can vanish or be locked between listing and stat.
            with contextlib.suppress(OSError):
                if entry.name.lower().endswith(".csv") and entry.is_file():
                    found[entry.path] = entry.stat().st_mtime
    return found


class _SupervisedObserver:
    """A watchdog observer that survives its directory going away.

    The OS watch belongs to the directory, not to its path. Once the directory
    is deleted, renamed or remounted, no more events arrive, yet the watchdog
    ``Observer`` thread stays alive. A supervisor thread therefore compares the
    path with the directory being watched and starts a new observer when they
    no longer match.
    """

    def __init__(self, handler: _ZROHandler, path: str) -> None:
        self._handler = handler
        self._path = path
        self._stop_event = threading.Event()
        self._thread = threading.Thread(target=self._supervise, daemon=True)
        self._observer: Optional[Observer] = None
        self._identity: Optional[tuple] = None
        self._baseline: Dict[str, float] = {}
        self.error: Optional[str] = None
        """Why the directory is not being watched right now, or ``None``."""

    def start(self) -> None:
        """Start watching. Raises ``OSError`` if the directory cannot be watched."""
        self._baseline = _scan_csvs(self._path)
        self._handler.set_baseline(self._baseline)
        self._attach()
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def join(self, timeout: Optional[float] = None) -> None:
        self._thread.join(timeout=timeout)

    def is_alive(self) -> bool:
        return self._thread.is_alive()

    def _directory_identity(self) -> tuple:
        stat = os.stat(self._path)
        return (stat.st_dev, stat.st_ino)

    def _attach(self) -> None:
        # Read the identity first: if the directory is swapped before the
        # observer starts, the next check sees a mismatch and attaches again.
        identity = self._directory_identity()
        observer = Observer()
        observer.daemon = True
        observer.schedule(self._handler, self._path, recursive=False)
        observer.start()
        self._observer = observer
        self._identity = identity

    def _detach(self) -> None:
        observer, self._observer = self._observer, None
        if observer is not None:
            observer.stop()
            observer.join(timeout=5.0)

    def _is_attached(self) -> bool:
        """Whether events still arrive for the directory at the watched path."""
        observer = self._observer
        # The identity alone is not enough: a recreated directory can get the
        # inode number of the deleted one. Its emitter thread has exited, though.
        return (
            self._directory_identity() == self._identity
            and observer is not None
            and observer.is_alive()
            and any(emitter.is_alive() for emitter in observer.emitters)
        )

    def _check(self) -> None:
        """Attach again if the watch was lost, and import what was missed."""
        try:
            if self._is_attached():
                return
            self._detach()
            self._attach()
            self._handler.catch_up(_scan_csvs(self._path), self._baseline)
        except Exception as exc:
            # Also covers non-OSErrors from watchdog: this thread must outlive
            # any single failure, or the watch is silently dead again.
            self._detach()
            if self.error is None:
                logger.warning("Watch on %s lost, will retry: %s", self._path, exc)
            self.error = f"Watched directory unavailable, retrying: {self._path}"
        else:
            self.error = None
            logger.info("Watch on %s restored", self._path)

    def _supervise(self) -> None:
        try:
            while not self._stop_event.wait(WATCH_CHECK_SECONDS):
                self._check()
        finally:
            self._detach()


def _attempt(src_path: str, status: str, detail: str, timestamp: Optional[str] = None) -> Dict:
    """Build a ``_last_attempt`` record.  Caller assigns it while holding ``_lock``."""
    return {
        "timestamp": timestamp or datetime.now(timezone.utc).isoformat(),
        "file": os.path.basename(src_path),
        "path": os.path.abspath(src_path),
        "status": status,
        "detail": detail,
    }


def _broadcast_event(payload: Dict) -> None:
    """Send an import event to every active SSE subscriber."""
    with _sub_lock:
        subscribers = list(_subscribers)
    for subscriber in subscribers:
        subscriber.put(payload)


def _measurement_signature(measurement: object) -> tuple:
    """Stable identity for deduplicating repeated rows from append-only logs."""
    if isinstance(measurement, dict):
        timestamp = measurement.get("timestamp")
        label = measurement.get("label")
        stimulus_rgb = tuple(measurement.get("stimulus_rgb", []))
        Y = measurement.get("Y")
        x = measurement.get("x")
        y = measurement.get("y")
    else:
        timestamp = getattr(measurement, "timestamp", None)
        label = getattr(measurement, "label", None)
        stimulus_rgb = tuple(getattr(measurement, "stimulus_rgb", ()))
        Y = getattr(measurement, "Y", None)
        x = getattr(measurement, "x", None)
        y = getattr(measurement, "y", None)
    return (timestamp, label, stimulus_rgb, Y, x, y)


def _swapped_date_signature(measurement: object) -> Optional[tuple]:
    """Return the signature with day and month exchanged, when representable."""
    signature = _measurement_signature(measurement)
    timestamp = signature[0]
    if not timestamp:
        return None
    try:
        dt = datetime.fromisoformat(timestamp)
        swapped = dt.replace(month=dt.day, day=dt.month)
    except (TypeError, ValueError):
        return None
    return (swapped.isoformat(), *signature[1:])


def _replace_measurement_timestamp(measurement: object, timestamp: str) -> object:
    if isinstance(measurement, dict):
        return {**measurement, "timestamp": timestamp}
    return replace(measurement, timestamp=timestamp)


def _merge_measurement(
    measurements: List[object],
    measurement: object,
    existing_signatures: Set[tuple],
    date_order_settled: bool = False,
) -> Tuple[bool, bool, bool]:
    """Merge one reading, returning (appended, duplicate, date_updated)."""
    signature = _measurement_signature(measurement)
    if signature in existing_signatures:
        return False, True, False
    for i, existing in enumerate(measurements):
        if _swapped_date_signature(existing) == signature:
            if not date_order_settled:
                return False, True, False
            measurements[i] = _replace_measurement_timestamp(existing, signature[0])
            existing_signatures.clear()
            existing_signatures.update(
                _measurement_signature(item) for item in measurements
            )
            return False, True, True
    measurements.append(measurement)
    existing_signatures.add(signature)
    return True, False, False


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def start_watching(
    path: str,
    session_getter: Callable[[], Optional[Dict]],
    session_saver: Callable[[], None],
    measurement_deserializer: Optional[Callable[[Dict], object]] = None,
    grayscale_level_count: int = 11,
    post_import_hook: Optional[Callable[[Dict], None]] = None,
    session_lock: Optional[threading.RLock] = None,
) -> None:
    """
    Start watching *path* for new or modified ``.csv`` files.

    Only one watcher can be active at a time.  Calling this while a watcher
    is already running first stops the old one.

    Parameters
    ----------
    path:
        Absolute path to the directory to watch.
    session_getter:
        Zero-argument callable that returns the current session dict (or
        ``None`` if no session is active).
    session_saver:
        Zero-argument callable that persists the current session to disk.
    measurement_deserializer:
        Optional callable that converts a raw measurement dict into the
        object type stored in session measurement lists (e.g.
        ``_deserialize_measurement`` from server.py).  When ``None`` the
        raw dicts are stored directly.
    grayscale_level_count:
        Number of grayscale levels required for a complete pre-cal ramp
        (used for auto-advancing the session step).  Defaults to 11.
    session_lock:
        Optional threading lock held while the session is read, mutated,
        and saved.  Prevents race conditions with concurrent session
        access (e.g. HTTP handlers or multiple import threads).

        Must be reentrant (``threading.RLock``) because ``session_saver``
        re-acquires the same lock internally via ``SessionStore.save_session``.
        A plain ``threading.Lock`` will deadlock.
    """
    global _observer, _handler, _watching_path, _watcher_error

    stop_watching()

    path = os.path.abspath(str(path))  # normalise pathlib.Path → str
    watched_file: Optional[str] = None

    if os.path.isdir(path):
        watch_dir = path
    elif path.lower().endswith(".csv") and os.path.isdir(os.path.dirname(path) or "."):
        watch_dir = os.path.dirname(path)
        watched_file = path
    else:
        raise ValueError(
            f"Watch path does not exist or is not a directory/CSV file: {path!r}"
        )

    handler = _ZROHandler(
        session_getter,
        session_saver,
        measurement_deserializer=measurement_deserializer,
        grayscale_level_count=grayscale_level_count,
        watched_file=watched_file,
        post_import_hook=post_import_hook,
        session_lock=session_lock,
    )
    observer = _SupervisedObserver(handler, watch_dir)
    observer.start()

    with _lock:
        _observer = observer
        _handler = handler
        _watching_path = path
        _watcher_error = None

    logger.info("File watcher started on %s", path)


def stop_watching() -> None:
    """Stop the active file watcher, if any."""
    global _observer, _handler, _watching_path

    with _lock:
        obs = _observer
        handler = _handler
        _observer = None
        _handler = None
        _watching_path = None

    if obs is not None and obs.is_alive():
        try:
            if handler is not None:
                handler.stop()
            obs.stop()
            obs.join(timeout=5.0)
        except Exception as exc:  # pragma: no cover
            logger.warning("Error stopping observer: %s", exc)
        logger.info("File watcher stopped")


def get_status() -> Dict:
    """
    Return the current watcher status.

    Returns
    -------
    dict with keys:
        ``watching`` (bool), ``path`` (str | None),
        ``last_import`` (dict | None), ``error`` (str | None)

    While the watched directory is unavailable, ``watching`` is false and
    ``error`` says so. ``path`` stays set, because watching resumes by itself.
    """
    diagnostics: Dict[str, Optional[object]] = {
        "watched_file": None,
        "watched_file_exists": None,
        "watched_file_size_bytes": None,
        "watched_file_mtime": None,
        "pending_files": 0,
        "last_event": None,
        "last_attempt": None,
    }

    handler = _handler
    if handler is not None:
        diagnostics["pending_files"] = len(handler._timers)
        if handler._watched_file:
            watched_file = handler._watched_file
            diagnostics["watched_file"] = watched_file
            diagnostics["watched_file_exists"] = os.path.exists(watched_file)
            if os.path.exists(watched_file):
                try:
                    stat = os.stat(watched_file)
                    diagnostics["watched_file_size_bytes"] = stat.st_size
                    diagnostics["watched_file_mtime"] = datetime.fromtimestamp(
                        stat.st_mtime
                    ).isoformat()
                except OSError:
                    pass

    with _lock:
        lost = _observer.error if _observer is not None else None
        return {
            "watching": _observer is not None and _observer.is_alive() and lost is None,
            "path": str(_watching_path) if _watching_path is not None else None,
            "last_import": _last_import,
            "error": lost or _watcher_error,
            "diagnostics": {
                **diagnostics,
                "last_event": _last_watch_event,
                "last_attempt": _last_attempt,
            },
        }


def subscribe() -> queue.Queue:
    """Create and register a per-client SSE queue."""
    q: queue.Queue = queue.Queue()
    with _sub_lock:
        _subscribers.append(q)
    return q


def unsubscribe(q: queue.Queue) -> None:
    """Remove a per-client SSE queue."""
    with _sub_lock:
        if q in _subscribers:
            _subscribers.remove(q)
