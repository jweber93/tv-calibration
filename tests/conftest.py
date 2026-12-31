"""
Shared pytest fixtures for the tv-calibration test suite.

Hardware interfaces (ADB subprocess, ZRO bridge HTTP, file watcher singleton)
are stubbed here so individual test files don't duplicate mock setup.
"""
from __future__ import annotations

import subprocess
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from calibrator.session import SessionStore


# ── Real-state guard (#741) ───────────────────────────────────────────────────

_STATE_DIRS = (".sessions", ".prefs", ".calibration-history")


def _snapshot_state() -> dict:
    """Fingerprint every file under the checkout's real state directories.

    Roots: the repo root (where SESSION_STORE_DIR / _PREFS_DIR live) and the
    working directory (where .calibration-history defaults).  Deliberately
    does not import server: the import below must not be able to delete real
    state before "before" is recorded.
    """
    snap: dict = {}
    for root in {Path(__file__).resolve().parents[1], Path.cwd().resolve()}:
        for name in _STATE_DIRS:
            base = root / name
            if not base.is_dir():
                continue
            for p in sorted(base.rglob("*")):
                if p.is_file():
                    st = p.stat()
                    snap[str(p)] = (st.st_size, st.st_mtime_ns)
    return snap


# Snapshot BEFORE importing server: the import runs store.load_sessions()
# against the real .sessions/, which deletes TTL-expired session files.
_BEFORE_STATE = _snapshot_state()


def _noop_load_sessions(self) -> None:
    return None


# Importing server calls store.load_sessions(), which deletes expired files
# (#741).  Stub the load for the duration of the first import; server is then
# cached in sys.modules and tests never trigger it against real state.
_real_load_sessions = SessionStore.load_sessions
SessionStore.load_sessions = _noop_load_sessions
try:
    import server  # noqa: F401
finally:
    SessionStore.load_sessions = _real_load_sessions


@pytest.fixture(scope="session", autouse=True)
def guard_real_state():
    """Fail the suite if anything touched the real state directories.

    #741: pytest run from a calibration checkout overwrites saved
    preferences, fills .sessions/, appends to .calibration-history/, and the
    server import deletes TTL-expired session files.  The import stub above
    and isolate_persistent_state keep tests off real state; this guard fails
    loudly if that ever regresses.
    """
    yield
    after = _snapshot_state()
    touched = sorted(
        k
        for k in set(_BEFORE_STATE) | set(after)
        if _BEFORE_STATE.get(k) != after.get(k)
    )
    if touched:
        pytest.fail(
            "pytest touched real calibration state (see #741):\n"
            + "\n".join(touched)
        )


@pytest.fixture(autouse=True)
def isolate_persistent_state(tmp_path, monkeypatch):
    """Point all persistent state at a per-test temp directory (#741).

    server.SESSION_STORE_DIR / _PREFS_DIR / _PREFS_PATH are fixed paths
    next to server.py and history defaults to .calibration-history in the
    CWD.  Every read site resolves the module attribute at call time
    (session_dir_getter lambda included), so patching is enough; existing
    per-test patches stack on top.
    """
    import server

    root = tmp_path / "state"
    root.mkdir(exist_ok=True)
    monkeypatch.setattr(server, "SESSION_STORE_DIR", root / ".sessions")
    monkeypatch.setattr(server, "_PREFS_DIR", root / ".prefs")
    monkeypatch.setattr(server, "_PREFS_PATH", root / ".prefs" / ".prefs.json")
    monkeypatch.setenv("TVCAL_HISTORY_DIR", str(root / ".calibration-history"))


# ── server.py module-global reset ─────────────────────────────────────────────

def reset_server_globals() -> None:
    """Return every mutable module global in server.py to its unconfigured state.

    This is the only definition: when server.py gains a new piece of
    module-level state, reset it here so no test file drifts out of date.
    """
    import server

    server._sessions.clear()
    server._watched_session.set(None)
    server._dogegen_state.proc = None
    server._dogegen_state.started_at = None
    server._dogegen_state.launch_cmd = []
    server._dogegen_state.last_error = None
    server._dogegen_config = {
        "path": "",
        "resolve_host": "",
        "window_pct": server._DOGEGEN_DEFAULT_WINDOW_PCT,
        "maxcll": server._DOGEGEN_DEFAULT_MAXCLL,
    }
    server._dogegen_agent.set("")
    server._zro_bridge.set("")
    server._llm_config = {"endpoint": "", "model": ""}
    server._prefs = {
        "dogegen": {},
        "bridge_url": "",
        "dogegen_agent_url": "",
        "watch_folder": "",
        "llm": {"endpoint": "", "model": ""},
        "session_defaults": {
            "signal_range": "full",
            "code_scale": "8bit",
            "pattern_generator": "dogegen",
        },
        "autocal": dict(server._AUTOCAL_DEFAULTS),
        "argyll": {
            "port": "",
            "instrument_name": "",
            "correction_path": "",
            "refresh_mode": "",
            "refresh_rate_hz": None,
            "integration_mode": "",
        },
    }
    server._llm_queues.clear()
    server._autocal_loops.clear()
    server._autocal_queues.clear()
    server._autocal_last_run.clear()
    server._autocal_confirm_events.clear()
    server._autocal_wait_ids.clear()


@pytest.fixture(autouse=True)
def isolate_server_globals(isolate_persistent_state, monkeypatch):
    """Reset server.py globals around every test, in every file.

    Also hides the host's process list: _external_dogegen_pid() runs a real
    ``pgrep -f "[Dd]ogegen"``, so a running Dogegen, or any shell command that
    mentions it, would fail the Dogegen tests.
    """
    import server

    monkeypatch.setattr(server, "_external_dogegen_pid", lambda: None)
    reset_server_globals()
    yield
    reset_server_globals()


# ── File watcher singleton reset ──────────────────────────────────────────────

def _stop_watcher_and_drain(fw) -> None:
    """Stop the watcher and wait for an import that is already running.

    stop_watching() cancels pending timers but does not wait for an in-flight
    import, which would then write _last_import into the next test.
    """
    handler = fw._handler
    fw.stop_watching()
    deadline = time.monotonic() + 5.0
    while handler is not None and handler._importing and time.monotonic() < deadline:
        time.sleep(0.01)


@pytest.fixture(autouse=True)
def reset_file_watcher():
    """Reset file watcher singleton state before and after every test.

    calibrator/file_watcher.py holds module-level singleton state (_observer,
    _subscribers, _last_import, _last_attempt, _watcher_error, ...).  Any test that calls a
    /api/watch/* endpoint or start_watching() directly leaves residual state
    that affects subsequent tests regardless of ordering.  Making this autouse
    ensures isolation without requiring each test file to remember to clean up.
    """
    import calibrator.file_watcher as fw

    _stop_watcher_and_drain(fw)
    with fw._sub_lock:
        fw._subscribers.clear()
    fw._last_import = None
    fw._last_attempt = None
    fw._last_watch_event = None
    fw._watcher_error = None

    yield

    _stop_watcher_and_drain(fw)
    with fw._sub_lock:
        fw._subscribers.clear()


# ── ADB / subprocess fixtures ─────────────────────────────────────────────────

def _adb_result(stdout: str = "", returncode: int = 0, stderr: str = ""):
    """Build a mock subprocess.CompletedProcess for ADB command results."""
    result = MagicMock(spec=subprocess.CompletedProcess)
    result.stdout = stdout
    result.returncode = returncode
    result.stderr = stderr
    return result


@pytest.fixture
def adb_device_found():
    """Patch subprocess.run: one ADB device is attached and online."""
    output = "List of devices attached\n192.168.1.100:5555\tdevice\n"
    with patch("subprocess.run", return_value=_adb_result(stdout=output)) as mock:
        yield mock


@pytest.fixture
def adb_no_device():
    """Patch subprocess.run: no ADB devices attached."""
    output = "List of devices attached\n"
    with patch("subprocess.run", return_value=_adb_result(stdout=output)) as mock:
        yield mock


@pytest.fixture
def adb_silent():
    """Patch subprocess.run: commands succeed with empty output (set/apply ops)."""
    with patch("subprocess.run", return_value=_adb_result()) as mock:
        yield mock


# ── ZRO Bridge / httpx fixtures ───────────────────────────────────────────────

def _httpx_response(json_data: dict, status_code: int = 200):
    """Build a mock httpx Response."""
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_data
    resp.raise_for_status = MagicMock()
    if status_code >= 400:
        import httpx
        resp.raise_for_status.side_effect = httpx.HTTPStatusError(
            "error", request=MagicMock(), response=MagicMock(text="bridge error")
        )
    return resp


@pytest.fixture
def zro_bridge_up(monkeypatch):
    """Patch httpx.get and httpx.post: ZRO bridge is reachable and healthy."""
    def _get(url, **kwargs):
        return _httpx_response({"ok": True, "version": "1.0", "backend": "pyautogui"})

    def _post(url, **kwargs):
        return _httpx_response({"result": "accepted"})

    monkeypatch.setattr("httpx.get", _get)
    monkeypatch.setattr("httpx.post", _post)


@pytest.fixture
def zro_bridge_down(monkeypatch):
    """Patch httpx.get and httpx.post: ZRO bridge connection refused."""
    import httpx

    def _raise(*args, **kwargs):
        raise httpx.ConnectError("Connection refused")

    monkeypatch.setattr("httpx.get", _raise)
    monkeypatch.setattr("httpx.post", _raise)
