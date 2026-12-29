#!/usr/bin/env python3
"""
ZRO Calibration Helper — web API backend.

Run with:
    uvicorn server:app --host 0.0.0.0 --port 8000
    # or: python server.py
"""

from __future__ import annotations

import asyncio
import collections
import concurrent.futures
import errno
import hashlib
import json
import logging
import math
import os
import queue
import shutil
import subprocess
import threading
import uuid
from contextlib import asynccontextmanager, suppress as context_suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Literal, Optional, Tuple, Union
from urllib.parse import urlparse

import anyio
import httpx

from fastapi import Body, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware

_MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB limit for CSV uploads
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, field_validator

from calcore.analysis import analyze as _calcore_analyze
from calcore.gamut import (
    assess_gamut_constraints as _assess_gamut_constraints,
    format_gamut_diagnosis as _format_gamut_diagnosis,
    gamut_diagnosis_to_dict as _gamut_diagnosis_to_dict,
)
from calcore.llm import (
    build_history_block as _build_history_block,
    call_llm as _call_llm,
    parse_adjustment_plan as _parse_adjustment_plan,
    predict_initial_settings as _predict_initial_settings,
    predict_next_settings as _predict_next_settings,
    probe_llm as _probe_llm,
    query_delta_summary as _query_delta_summary,
    query_gamut_advice as _query_gamut_advice,
    query_next_patch_strategy as _query_next_patch_strategy,
    query_patch_optimization as _query_patch_optimization,
    query_remediation as _query_remediation,
    query_pass_decision as _query_pass_decision,
)
from calcore.models import AnalysisConfig, LLMConfig, Patch, TVSettings
from calibrator import TV_PROFILES, get_tv_profile as _get_tv_profile
from calibrator.history import (
    history_summary as _history_summary,
    load_baseline as _load_baseline,
    load_history as _load_history,
    load_report_snapshot as _load_report_snapshot,
    record_session as _record_session,
    update_baseline as _update_baseline,
    update_history_entry as _update_history_entry,
)
from calibrator.file_watcher import (
    get_status as _fw_status,
    start_watching as _fw_start,
    stop_watching as _fw_stop,
    _broadcast_event as _fw_broadcast,
    subscribe as _fw_subscribe,
    unsubscribe as _fw_unsubscribe,
)
from calibrator.quality import QG_LUMINANCE_PCT
from calibrator.reports import (
    comparison_payload_from_reports as _comparison_payload_from_reports,
    render_comparison_html as _render_comparison_html,
    render_comparison_pdf as _render_comparison_pdf,
    render_report_html as _render_report_html,
    render_report_pdf as _render_report_pdf,
    report_payload as _report_payload,
)
from calibrator.osd import translate_from_adjustment_plan as _osd_translate
from calibrator.session import (
    PatchMismatch,
    cms_patches as _cms_patches,
    cv as _cv,
    MODE_OPTIONS,
    SDR_AMBIENT_GUIDE,
    SessionStore,
    deserialize_measurement as _deserialize_measurement,
    grayscale_levels_for_ramp as _grayscale_levels_for_ramp,
    now as _now,
    repass_phase_used as _repass_phase_used,
    scoring_target as _scoring_target,
    scoring_target_for_step as _scoring_target_for_step,
    session_view as _session_view,
)
from calibrator.utils import (
    atomic_write_text as _atomic_write_text,
    get_phase_completeness as _get_phase_completeness,
    get_phase_measurements as _get_phase_measurements,
    get_phase_patch_count as _get_phase_patch_count,
    get_phase_references as _get_phase_references,
)
import calibrator.adb_control as _adb
from calibrator.autocal import ControllerConfig
from calibrator.autocal_apply import (
    AdbApplyTarget,
    ApplyTarget,
    FallbackApplyTarget,
    MeasurementSource,
    ManualApplyTarget,
)
from calibrator.autocal_loop import AutocalCancelled, AutocalLoop, CONTROL_CANONICAL_NAME, admit_cms_controls

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# In-memory log buffer — streams recent log records to the frontend
# ---------------------------------------------------------------------------


class _LogBuffer(logging.Handler):
    """Circular buffer of recent log records with SSE subscriber support."""

    MAX_LINES = 500

    def __init__(self) -> None:
        super().__init__()
        self._lines: collections.deque = collections.deque(maxlen=self.MAX_LINES)
        self._subscribers: List[queue.Queue] = []
        self._sub_lock = threading.Lock()
        self.setFormatter(
            logging.Formatter(
                "%(asctime)s %(levelname)s %(name)s — %(message)s", "%H:%M:%S"
            )
        )

    def emit(self, record: logging.LogRecord) -> None:
        try:
            line = self.format(record)
        except Exception:
            return
        self._lines.append(line)
        with self._sub_lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(line)
            except queue.Full:
                pass

    def snapshot(self) -> List[str]:
        return list(self._lines)

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=200)
        with self._sub_lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._sub_lock:
            try:
                self._subscribers.remove(q)
            except ValueError:
                pass


_log_buffer = _LogBuffer()
_log_buffer.setLevel(logging.DEBUG)
logging.getLogger().addHandler(_log_buffer)
logging.getLogger().setLevel(logging.DEBUG)


def _validate_startup_config() -> List[str]:
    """Validate required config paths and settings at startup. Returns list of warnings."""
    warnings: List[str] = []

    if not SESSION_STORE_DIR.exists():
        try:
            SESSION_STORE_DIR.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            warnings.append(
                f"Cannot create session store directory {SESSION_STORE_DIR}: {exc}"
            )

    if not os.access(SESSION_STORE_DIR, os.W_OK):
        warnings.append(f"Session store directory {SESSION_STORE_DIR} is not writable")

    if not _PREFS_DIR.exists():
        try:
            _PREFS_DIR.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            warnings.append(f"Cannot create prefs directory {_PREFS_DIR}: {exc}")

    if _PREFS_DIR.exists() and not os.access(_PREFS_DIR, os.W_OK):
        warnings.append(f"Prefs directory {_PREFS_DIR} is not writable")

    if _PREFS_PATH.is_dir():
        # Legacy defense: older deployments bind-mounted .prefs.json itself
        # (rather than its parent directory), and mounting a host file that
        # didn't exist yet made Docker create a directory in its place.
        warnings.append(
            f"Prefs path {_PREFS_PATH} is a directory, not a file — this usually "
            "happens when a container bind-mounts a host file that didn't exist "
            "yet, so Docker created a directory in its place. Attempting to "
            "self-heal by removing the empty directory."
        )
        try:
            _PREFS_PATH.rmdir()
        except OSError as exc:
            warnings.append(
                f"Could not remove {_PREFS_PATH} automatically ({exc}); preferences "
                "will not persist until the host-side path is fixed (delete the "
                "directory on the host, or pre-create it as an empty file, then "
                "restart the container)."
            )
    elif _PREFS_PATH.exists() and not os.access(_PREFS_PATH, os.W_OK):
        warnings.append(f"Prefs file {_PREFS_PATH} exists but is not writable")

    dogegen_path = os.getenv("DOGEGEN_PATH", "").strip()
    if dogegen_path and not Path(dogegen_path).exists():
        warnings.append(f"DOGEGEN_PATH points to non-existent file: {dogegen_path}")

    return warnings


@asynccontextmanager
async def lifespan(app: FastAPI):
    startup_warnings = _validate_startup_config()
    _load_prefs()
    # Bump asyncio's default thread pool so async SSE generators
    # (which use asyncio.to_thread for queue reads) don't exhaust
    # the default min(32, cpu_count+4) pool under many concurrent tabs.
    _loop = asyncio.get_running_loop()
    _executor = concurrent.futures.ThreadPoolExecutor(max_workers=128)
    _loop.set_default_executor(_executor)
    for w in startup_warnings:
        logger.warning(f"Startup validation: {w}")
    if startup_warnings:
        logger.info(
            f"Server started with {len(startup_warnings)} configuration warning(s)"
        )
    else:
        logger.info("Server started with all validations passing")
    cleanup_task = asyncio.create_task(_session_cleanup_loop())
    yield
    cleanup_task.cancel()
    _executor.shutdown(wait=False)
    with context_suppress(asyncio.CancelledError):
        await cleanup_task


async def _session_cleanup_loop() -> None:
    """Periodically evict sessions that have exceeded SESSION_TTL."""
    while True:
        await asyncio.sleep(3600)
        try:
            expired = store.evict_expired_sessions()
            if expired:
                logger.info("Evicted %d expired session(s)", len(expired))
        except Exception:
            logger.exception("Error during session cleanup")


app = FastAPI(title="ZRO Calibration Helper", lifespan=lifespan)

_cors_origins_raw = os.getenv("CORS_ALLOW_ORIGINS", "http://localhost:5173,http://localhost:8000").strip()
_cors_origins = [o.strip() for o in _cors_origins_raw.split(",") if o.strip()] if _cors_origins_raw else ["http://localhost:5173", "http://localhost:8000"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization"],
)


def _origin_allowed_for_host(origin: str, host: str) -> bool:
    normalized = origin.rstrip("/")
    if normalized in _cors_origins:
        return True
    parsed = urlparse(normalized)
    return bool(parsed.netloc) and parsed.netloc.lower() == (host or "").lower()


@app.middleware("http")
async def reject_cross_site_state_changes(request: Request, call_next):
    """Block cross-site POST/DELETE before a handler can run (#877)."""
    if request.method in ("POST", "DELETE"):
        origin = request.headers.get("origin")
        if origin and not _origin_allowed_for_host(origin, request.headers.get("host", "")):
            return JSONResponse(
                status_code=403, content={"detail": "Cross-origin request rejected"}
            )
    return await call_next(request)


SESSION_STORE_DIR = Path(__file__).parent / ".sessions"
SESSION_TTL = timedelta(days=7)


class _WatchedSessionState:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sid: Optional[str] = None

    def get(self) -> Optional[str]:
        with self._lock:
            return self._sid

    def set(self, sid: Optional[str]) -> None:
        with self._lock:
            self._sid = sid


class _DogegenState:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.proc: Optional[subprocess.Popen] = None
        self.started_at: Optional[datetime] = None
        self.launch_cmd: List[str] = []
        self.last_error: Optional[str] = None

    def is_running(self) -> bool:
        with self._lock:
            if self.proc is None:
                return False
            if self.proc.poll() is None:
                return True
            self.proc = None
            self.started_at = None
            return False

    def get_started_at(self) -> Optional[datetime]:
        with self._lock:
            return self.started_at

    def get_proc_pid(self) -> Optional[int]:
        with self._lock:
            return self.proc.pid if self.proc is not None else None

    def get_last_error(self) -> Optional[str]:
        with self._lock:
            return self.last_error

    def get_launch_cmd(self) -> List[str]:
        with self._lock:
            return list(self.launch_cmd)

    def set_started(self, proc: subprocess.Popen, started_at: datetime, cmd: List[str]) -> None:
        with self._lock:
            self.proc = proc
            self.started_at = started_at
            self.launch_cmd = list(cmd)
            self.last_error = None

    def set_failed(self, cmd: List[str], error: str) -> None:
        with self._lock:
            self.proc = None
            self.started_at = None
            self.launch_cmd = list(cmd)
            self.last_error = error

    def set_last_error(self, error: str) -> None:
        with self._lock:
            self.last_error = error

    def terminate(self) -> None:
        with self._lock:
            if self.proc is not None:
                try:
                    self.proc.terminate()
                    self.proc.wait(timeout=3)
                except Exception:
                    try:
                        self.proc.kill()
                    except Exception:
                        pass
                finally:
                    self.proc = None
                    self.started_at = None


class _ZroBridgeState:
    def __init__(self, url: str) -> None:
        self._lock = threading.Lock()
        self._url = url

    def get(self) -> str:
        with self._lock:
            return self._url

    def set(self, url: str) -> None:
        with self._lock:
            self._url = url


class _DogegenAgentState:
    """URL of a remote Dogegen Companion Agent (#584), mirroring
    _ZroBridgeState. Empty = today's local-Popen behavior, unchanged."""

    def __init__(self, url: str) -> None:
        self._lock = threading.Lock()
        self._url = url

    def get(self) -> str:
        with self._lock:
            return self._url

    def set(self, url: str) -> None:
        with self._lock:
            self._url = url


_watched_session = _WatchedSessionState()
_dogegen_state = _DogegenState()
_zro_bridge = _ZroBridgeState(os.getenv("ZRO_BRIDGE_URL", "http://localhost:7070").rstrip("/"))
_dogegen_agent = _DogegenAgentState(os.getenv("DOGEGEN_AGENT_URL", "").strip().rstrip("/"))
_DOGEGEN_AGENT_TIMEOUT = 5.0
_DOGEGEN_READY_DELAY_SECONDS = 2.0
_DOGEGEN_DEFAULT_WINDOW_PCT = 10
_DOGEGEN_DEFAULT_MAXCLL = 1000
# Env defaults for the AI assistant (#837). Saved prefs win per field; these
# are never written back into _prefs, so an unrelated save cannot pin them.
_llm_config: Dict[str, str] = {
    "endpoint": os.getenv("LITELLM_ENDPOINT", "").strip(),
    "model": os.getenv("LITELLM_MODEL", "").strip(),
}


def _effective_llm() -> Dict[str, str]:
    saved = _prefs.get("llm")
    if not isinstance(saved, dict):
        saved = {}

    def _pick(field: str) -> str:
        value = saved.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
        return _llm_config.get(field, "")

    return {"endpoint": _pick("endpoint"), "model": _pick("model")}


_dogegen_config: Dict[str, Any] = {
    "path": os.getenv("DOGEGEN_PATH", "").strip(),
    "resolve_host": os.getenv("DOGEGEN_RESOLVE_HOST", "").strip(),
    "window_pct": int(os.getenv("DOGEGEN_WINDOW_PCT", str(_DOGEGEN_DEFAULT_WINDOW_PCT))),
    "maxcll": int(os.getenv("DOGEGEN_MAXCLL", str(_DOGEGEN_DEFAULT_MAXCLL))),
}

# Per-session LLM SSE subscriber queues
_llm_queues: Dict[str, List[queue.Queue]] = {}
_llm_queues_lock = threading.Lock()

# Per-session autocal run state + SSE subscriber queues.
# Value is normally an AutocalLoop, or a StartingAutocalLoop placeholder while
# a run is starting up (registered atomically in autocal_run before validation
# to close the check-then-register race — #641).
_autocal_loops: Dict[str, Union["AutocalLoop", "StartingAutocalLoop"]] = {}
_autocal_loops_lock = threading.Lock()
_autocal_queues: Dict[str, List[queue.Queue]] = {}
_autocal_queues_lock = threading.Lock()
# Full history of the most recently completed run per session, for
# GET /api/session/{sid}/autocal/history — cleared only by a new run starting.
_autocal_last_run: Dict[str, Dict[str, Any]] = {}
_autocal_history_lock = threading.Lock()
# Per-session gate the manual/ADB-fallback apply path blocks on until the user
# confirms (via POST .../autocal/confirm) that they've made the instructed
# change on the TV — see AutocalLoop.confirm_step (roadmap Item 1e/1f).
_autocal_confirm_events: Dict[str, threading.Event] = {}
# Current pause's wait id per session, guarded by _autocal_confirm_lock.
# A confirm only releases the pause whose id it carries (#848).
_autocal_wait_ids: Dict[str, str] = {}
_autocal_confirm_lock = threading.Lock()
_AUTOCAL_BRIDGE_TIMEOUT = 30.0
_AUTOCAL_POLL_INTERVAL = 0.5

store = SessionStore(
    session_dir_getter=lambda: SESSION_STORE_DIR,
    ttl_getter=lambda: SESSION_TTL,
    watched_session_id_getter=lambda: _watched_session.get(),
)
store.load_sessions()

_sessions = store.sessions

# ---------------------------------------------------------------------------
# Preferences — persisted to .prefs/.prefs.json, loaded on startup
# ---------------------------------------------------------------------------
# The file lives inside its own directory (rather than being bind-mounted
# directly) so Docker/Unraid bind-mount the *directory* — mounting the file
# itself turns it into a mount point that can't be renamed or replaced over
# (see _save_prefs' EBUSY handling and the self-heal below for the fallout
# when a deployment still does that).
_PREFS_DIR = Path(__file__).parent / ".prefs"
_PREFS_PATH = _PREFS_DIR / ".prefs.json"
_AUTOCAL_DEFAULTS: Dict[str, Any] = {
    "apply_mode": "manual",
    "damping": ControllerConfig().damping,
    "max_iterations": 8,
    "skip_stalled_controls": False,
    "bridge_timeout": _AUTOCAL_BRIDGE_TIMEOUT,
    "bridge_poll_interval": _AUTOCAL_POLL_INTERVAL,
}

_prefs: Dict[str, Any] = {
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
    "autocal": dict(_AUTOCAL_DEFAULTS),
    # Selected ArgyllCMS meter (issue #531) — port is the spotread -c listno
    # index; instrument_name is the display string from the last discovery
    # scan, kept alongside so the UI can show a selection without re-scanning.
    # correction_path (issue #535) is the CCMX/CCSS meter-correction file
    # passed through to spotread -X; colorimeters need one on wide-gamut
    # panels, spectrophotometers (i1Pro) don't. refresh_mode/refresh_rate_hz/
    # integration_mode (issue #600) tune spotread -Y for flicker-prone panels
    # (PWM-dimmed backlights, some VA/edge-lit LCDs) — all empty by default,
    # which reproduces the original -e -O read exactly.
    "argyll": {
        "port": "",
        "instrument_name": "",
        "correction_path": "",
        "refresh_mode": "",
        "refresh_rate_hz": None,
        "integration_mode": "",
    },
}


def _load_prefs() -> None:
    """Read .prefs.json and apply to live globals. Env vars set initial values;
    saved prefs overwrite them so the user's last UI choice always wins."""
    if not _PREFS_PATH.exists():
        return
    if _PREFS_PATH.is_dir():
        logger.warning("%s is a directory, not a file; using defaults", _PREFS_PATH)
        return
    try:
        saved = json.loads(_PREFS_PATH.read_text(encoding="utf-8"))
    except Exception:
        logger.warning("Failed to parse .prefs.json; using defaults", exc_info=True)
        return
    for key in ("dogegen", "bridge_url", "dogegen_agent_url", "watch_folder", "session_defaults", "argyll"):
        if key in saved:
            _prefs[key] = saved[key]
    if isinstance(saved.get("llm"), dict):
        _prefs["llm"] = {
            field: saved["llm"][field] if isinstance(saved["llm"].get(field), str) else ""
            for field in ("endpoint", "model")
        }
    else:
        _prefs["llm"] = {"endpoint": "", "model": ""}
    if "autocal" in saved:
        # Merge onto defaults so a prefs file saved before a new autocal field
        # was added doesn't silently drop the field for the rest of the run.
        _prefs["autocal"] = {**_AUTOCAL_DEFAULTS, **saved["autocal"]}
    for field in ("path", "resolve_host", "window_pct", "maxcll"):
        # A blank value means unset, so it must not hide the env var.
        if _prefs.get("dogegen", {}).get(field) not in (None, ""):
            _dogegen_config[field] = _prefs["dogegen"][field]
    if _prefs.get("bridge_url"):
        _zro_bridge.set(_prefs["bridge_url"])
    if _prefs.get("dogegen_agent_url"):
        _dogegen_agent.set(_prefs["dogegen_agent_url"])


def _save_prefs() -> None:
    """Snapshot current globals into _prefs and write atomically."""
    # bridge_url is only written by POST /api/bridge/url: snapshotting the live
    # value here would pin ZRO_BRIDGE_URL into prefs on any unrelated save.
    # Dogegen settings are only written by POST /api/dogegen/config: snapshotting
    # the live values here would pin DOGEGEN_* into prefs on any unrelated save.
    payload = json.dumps(_prefs, indent=2)
    try:
        try:
            _atomic_write_text(_PREFS_PATH, payload)
        except OSError as exc:
            if exc.errno != errno.EBUSY:
                raise
            # .prefs.json is a bind-mounted single file (common when the host
            # pre-creates it for Docker); the mount point itself can't be
            # replaced via rename, so fall back to writing the contents
            # in place instead of swapping the inode.
            _PREFS_PATH.write_text(payload, encoding="utf-8")
    except OSError as exc:
        logger.warning("Could not save preferences to %s: %s", _PREFS_PATH, exc)
    except Exception as exc:
        logger.error("Unexpected error saving preferences: %s", exc)


_save_session = store.save_session


class CreateSessionReq(BaseModel):
    tv_key: str = "u8g"
    sdr_peak_nits: Optional[float] = None


class SelectModeReq(BaseModel):
    mode: str
    sdr_peak_nits: Optional[float] = None


class GammaWorkflowReq(BaseModel):
    workflow: str


class LightSpaceTierReq(BaseModel):
    tier: str
    ramp_steps: int


class SignalRangeReq(BaseModel):
    signal_range: str


class PatternGeneratorReq(BaseModel):
    pattern_generator: str


class CodeScaleReq(BaseModel):
    code_scale: str


class GrayscaleRampReq(BaseModel):
    ramp_steps: int


class JumpToStepReq(BaseModel):
    step_index: int


class DogegenConfigReq(BaseModel):
    path: Optional[str] = None
    resolve_host: Optional[str] = None
    window_pct: Optional[int] = None
    maxcll: Optional[int] = None
    agent_url: Optional[str] = None


class PrefsReq(BaseModel):
    signal_range: Optional[str] = None
    code_scale: Optional[str] = None
    pattern_generator: Optional[str] = None
    llm_endpoint: Optional[str] = None
    llm_model: Optional[str] = None
    watch_folder: Optional[str] = None
    autocal_apply_mode: Optional[str] = None
    autocal_damping: Optional[float] = None
    autocal_max_iterations: Optional[int] = None
    autocal_skip_stalled_controls: Optional[bool] = None
    autocal_bridge_timeout: Optional[float] = None
    autocal_bridge_poll_interval: Optional[float] = None


class AutocalRunReq(BaseModel):
    colours: Optional[List[str]] = None
    apply_mode: Optional[str] = None
    damping: Optional[float] = None
    max_iterations: Optional[int] = None
    skip_stalled_controls: Optional[bool] = None
    bridge_timeout: Optional[float] = None
    bridge_poll_interval: Optional[float] = None
    device: Optional[str] = None


class AutocalConfirmReq(BaseModel):
    wait_id: Optional[str] = None


class AdbCmsSetReq(BaseModel):
    channel: str
    control: str
    value: int
    device: Optional[str] = None


class AdbCmsAdjustReq(BaseModel):
    channel: str
    control: str
    delta: int
    device: Optional[str] = None


class AdbCmsGetReq(BaseModel):
    channel: str
    control: str
    device: Optional[str] = None


class AdbPictureSetReq(BaseModel):
    control: str
    value: int
    device: Optional[str] = None


class AdbPictureGetReq(BaseModel):
    control: str
    device: Optional[str] = None


class TvSettingsReq(BaseModel):
    """Current TV hardware slider values for LLM context (#96)."""

    two_point_wb: Optional[Dict[str, int]] = None
    multipoint_wb: Optional[Dict[str, Any]] = None
    cms_sliders: Optional[Dict[str, Any]] = None


class ZroBridgeConfigBody(BaseModel):
    url: str


class ZroBridgeInstrumentBody(BaseModel):
    port: Optional[str] = None
    instrument_name: Optional[str] = None
    correction_path: Optional[str] = None
    refresh_mode: Optional[Literal["refresh", "non_refresh"]] = None
    refresh_rate_hz: Optional[float] = None
    integration_mode: Optional[Literal["non_adaptive", "averaging"]] = None


class ZroBridgeMeasureBody(BaseModel):
    url: Optional[str] = None
    session_id: Optional[str] = None


class WatchConfigBody(BaseModel):
    path: str
    sid: str


class WatchStartBody(BaseModel):
    path: str


class LlmConfigureReq(BaseModel):
    endpoint: Optional[str] = None
    model: Optional[str] = None
    api_key: Optional[str] = None
    temperature: Optional[float] = None
    timeout: Optional[float] = None


class LlmProbeReq(BaseModel):
    endpoint: str
    model: str
    api_key: str = ""


class SuggestedPatchBody(BaseModel):
    nits: float
    r: int
    g: int
    b: int
    priority: str
    label: str = ""
    rationale: str = ""


class RunPatchesReq(BaseModel):
    patches: List[SuggestedPatchBody]


def _find_dogegen_executable() -> Optional[str]:
    configured = (_dogegen_config.get("path") or "").strip()
    candidates = []
    if configured:
        candidates.append(configured)
    candidates.append(str(Path(__file__).parent / "tools" / "dogegen" / "Dogegen.exe"))
    on_path = shutil.which("Dogegen.exe") or shutil.which("dogegen.exe")
    if on_path:
        candidates.append(on_path)
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return str(Path(candidate))
    return None


def _managed_dogegen_is_running() -> bool:
    return _dogegen_state.is_running()


def _external_dogegen_pid() -> Optional[int]:
    try:
        if os.name == "nt":
            for image in ("Dogegen.exe", "Dogegen64.exe"):
                proc = subprocess.run(
                    ["tasklist", "/FO", "CSV", "/NH", "/FI", f"IMAGENAME eq {image}"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                lines = [
                    line.strip() for line in proc.stdout.splitlines() if line.strip()
                ]
                for line in lines:
                    if "No tasks are running" in line:
                        continue
                    parts = [part.strip().strip('"') for part in line.split('","')]
                    if len(parts) >= 2 and parts[0].lower().startswith("dogegen"):
                        try:
                            return int(parts[1])
                        except ValueError:
                            continue
            return None

        proc = subprocess.run(
            ["pgrep", "-f", "[Dd]ogegen"],
            capture_output=True,
            text=True,
            check=False,
        )
        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                return int(line)
            except ValueError:
                continue
    except Exception:
        return None
    return None


# ── Dogegen Companion Agent proxy (#585b) ───────────────────────────────────
#
# Contract with tools/dogegen-agent/agent.py (see tools/dogegen-agent/README.md):
#   GET  {agent_url}/status         -> payload shape-compatible with
#                                      _dogegen_status_payload() below (running,
#                                      managed, ready, ready_in_ms, pid, path,
#                                      configured, last_error, launch_cmd,
#                                      resolve_host, window_pct, maxcll).
#   POST {agent_url}/start {"mode"} -> {"ok", "already_running", **status}
#   POST {agent_url}/stop           -> {"ok", "already_stopped", **status}
# The agent owns all Popen/tasklist/pgrep logic; this backend only forwards
# session.mode and reads the agent's response back, adding agent_url /
# agent_reachable so the frontend can distinguish local vs. remote state.

def _dogegen_agent_error_message(exc: Exception) -> str:
    if isinstance(exc, httpx.ConnectError):
        return "Cannot reach Dogegen Companion Agent — is it running on the Windows PC?"
    if isinstance(exc, httpx.TimeoutException):
        return "Dogegen Companion Agent timed out — check the Windows PC and network."
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.text or str(exc)
    return str(exc)


def _dogegen_agent_unreachable_payload(url: str, error: str) -> Dict[str, Any]:
    return {
        "configured": False,
        "path": None,
        "running": False,
        "pid": None,
        "managed": False,
        "ready": False,
        "ready_in_ms": 0,
        "resolve_host": "",
        "window_pct": _DOGEGEN_DEFAULT_WINDOW_PCT,
        "maxcll": _DOGEGEN_DEFAULT_MAXCLL,
        "last_error": error,
        "launch_cmd": [],
        "agent_url": url,
        "agent_reachable": False,
    }


def _dogegen_status_payload_via_agent(url: str) -> Dict[str, Any]:
    """Proxy GET {url}/status — readiness/pid/etc. come from the agent's own
    payload, not local _dogegen_state (#585b)."""
    try:
        resp = httpx.get(f"{url}/status", timeout=_DOGEGEN_AGENT_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        return _dogegen_agent_unreachable_payload(url, _dogegen_agent_error_message(exc))
    data["agent_url"] = url
    data["agent_reachable"] = True
    return data


def _dogegen_status_payload(url_override: Optional[str] = None) -> Dict[str, Any]:
    """url_override lets a caller test a candidate agent URL (e.g. the
    frontend's "Test connection" button) without first persisting it via
    /api/dogegen/config — mirrors the ZRO Bridge's ?url= passthrough (#555)."""
    agent_url = (
        url_override.strip()
        if (url_override is not None and url_override.strip())
        else _dogegen_agent.get()
    )
    if agent_url:
        return _dogegen_status_payload_via_agent(agent_url)

    path = _find_dogegen_executable()
    managed_running = _managed_dogegen_is_running()
    external_pid = None if managed_running else _external_dogegen_pid()
    running = managed_running or external_pid is not None
    ready = False
    ready_in_ms = 0
    if external_pid is not None:
        ready = True
    elif managed_running:
        started_at = _dogegen_state.get_started_at()
        elapsed = (
            0.0
            if started_at is None
            else (_now() - started_at).total_seconds()
        )
        ready = elapsed >= _DOGEGEN_READY_DELAY_SECONDS
        if not ready:
            ready_in_ms = max(0, int((_DOGEGEN_READY_DELAY_SECONDS - elapsed) * 1000))
    return {
        "configured": bool(path),
        "path": path,
        "running": running,
        "pid": _dogegen_state.get_proc_pid() if managed_running else external_pid,
        "managed": managed_running,
        "ready": ready,
        "ready_in_ms": ready_in_ms,
        "resolve_host": _dogegen_config.get("resolve_host") or "",
        "window_pct": int(_dogegen_config.get("window_pct") or _DOGEGEN_DEFAULT_WINDOW_PCT),
        "maxcll": int(_dogegen_config.get("maxcll") or _DOGEGEN_DEFAULT_MAXCLL),
        "last_error": _dogegen_state.get_last_error(),
        "launch_cmd": _dogegen_state.get_launch_cmd(),
        "agent_url": "",
    }


def _dogegen_command_for_session(session: Dict[str, Any], exe_path: str) -> List[str]:
    mode = session.get("mode")
    window_pct = int(_dogegen_config.get("window_pct") or _DOGEGEN_DEFAULT_WINDOW_PCT)
    maxcll = int(_dogegen_config.get("maxcll") or _DOGEGEN_DEFAULT_MAXCLL)
    resolve_host = (_dogegen_config.get("resolve_host") or "").strip()
    if mode == "HDR10":
        cmd = [exe_path, "mode 10_hdr", f"maxcll {maxcll}"]
        resolve_arg = (
            f"resolve_hdr {resolve_host} {window_pct}"
            if resolve_host
            else f"resolve_hdr {window_pct}"
        )
        cmd.append(resolve_arg)
        return cmd
    if mode == "SDR":
        host = resolve_host or "127.0.0.1"
        return [exe_path, f"maxcll {maxcll}", f"resolve_sdr {host}"]
    return [exe_path]


def _dogegen_agent_request_error(url: str, exc: Exception) -> HTTPException:
    if isinstance(exc, httpx.HTTPStatusError):
        return HTTPException(exc.response.status_code, _dogegen_agent_error_message(exc))
    return HTTPException(502, _dogegen_agent_error_message(exc))


def _start_dogegen_via_agent(url: str, session: Dict[str, Any]) -> Dict[str, Any]:
    try:
        resp = httpx.post(
            f"{url}/start", json={"mode": session.get("mode")}, timeout=_DOGEGEN_AGENT_TIMEOUT
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        raise _dogegen_agent_request_error(url, exc) from exc
    data["agent_url"] = url
    data["agent_reachable"] = True
    return data


def _stop_dogegen_via_agent(url: str) -> Dict[str, Any]:
    try:
        resp = httpx.post(f"{url}/stop", timeout=_DOGEGEN_AGENT_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        raise _dogegen_agent_request_error(url, exc) from exc
    data["agent_url"] = url
    data["agent_reachable"] = True
    return data


def _start_dogegen_for_session(session: Dict[str, Any]) -> Dict[str, Any]:
    agent_url = _dogegen_agent.get()
    if agent_url:
        return _start_dogegen_via_agent(agent_url, session)

    with _dogegen_state._lock:
        if _managed_dogegen_is_running() or _external_dogegen_pid() is not None:
            return {"ok": True, "already_running": True, **_dogegen_status_payload()}
        exe_path = _find_dogegen_executable()
        if not exe_path:
            error = (
                "Dogegen.exe not found. Set DOGEGEN_PATH, configure it in the app, "
                "or place it at tools/dogegen/Dogegen.exe."
            )
            _dogegen_state.set_last_error(error)
            raise HTTPException(400, error)
        cmd = _dogegen_command_for_session(session, exe_path)
        try:
            kwargs: Dict[str, Any] = {"cwd": str(Path(exe_path).parent)}
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            proc = subprocess.Popen(cmd, **kwargs)
            _dogegen_state.set_started(proc, _now(), cmd)
            return {"ok": True, "already_running": False, **_dogegen_status_payload()}
        except Exception as exc:
            _dogegen_state.set_failed(cmd, str(exc))
            raise HTTPException(500, f"Failed to start Dogegen: {exc}") from exc


def _stop_dogegen() -> Dict[str, Any]:
    agent_url = _dogegen_agent.get()
    if agent_url:
        return _stop_dogegen_via_agent(agent_url)

    with _dogegen_state._lock:
        if not _managed_dogegen_is_running():
            return {"ok": True, "already_stopped": True, **_dogegen_status_payload()}
        _dogegen_state.terminate()
        return {"ok": True, "already_stopped": False, **_dogegen_status_payload()}


def _watch_status_payload() -> Dict[str, Any]:
    status = _fw_status()
    sid = _watched_session.get()
    status["session_id"] = sid
    status["session_exists"] = bool(sid and sid in _sessions)
    return status


def _llm_subscribe(sid: str) -> "queue.Queue[Dict[str, Any]]":
    q: queue.Queue = queue.Queue(maxsize=100)
    with _llm_queues_lock:
        _llm_queues.setdefault(sid, []).append(q)
    return q


def _llm_unsubscribe(sid: str, q: "queue.Queue[Dict[str, Any]]") -> None:
    with _llm_queues_lock:
        listeners = _llm_queues.get(sid, [])
        try:
            listeners.remove(q)
        except ValueError:
            pass
        if not listeners:
            _llm_queues.pop(sid, None)


def _llm_broadcast(sid: str, payload: Dict[str, Any]) -> None:
    with _llm_queues_lock:
        listeners = list(_llm_queues.get(sid, []))
    for q in listeners:
        try:
            q.put_nowait(payload)
        except queue.Full:
            logger.warning("LLM event queue full for session %s; dropping event", sid)


def _autocal_subscribe(sid: str) -> "queue.Queue[Dict[str, Any]]":
    q: queue.Queue = queue.Queue(maxsize=200)
    with _autocal_queues_lock:
        _autocal_queues.setdefault(sid, []).append(q)
    return q


def _autocal_unsubscribe(sid: str, q: "queue.Queue[Dict[str, Any]]") -> None:
    with _autocal_queues_lock:
        listeners = _autocal_queues.get(sid, [])
        try:
            listeners.remove(q)
        except ValueError:
            pass
        if not listeners:
            _autocal_queues.pop(sid, None)


def _autocal_broadcast(sid: str, payload: Dict[str, Any]) -> None:
    with _autocal_queues_lock:
        listeners = list(_autocal_queues.get(sid, []))
    for q in listeners:
        try:
            q.put_nowait(payload)
        except queue.Full:
            logger.warning("Autocal event queue full for session %s; dropping event", sid)


class _SessionCmsMeasurementSource(MeasurementSource):
    """Triggers a ZRO Bridge measurement and returns the new CMS reading.

    The ArgyllCMS backend answers with the reading itself, which is saved and
    returned. Other backends only fire ColourSpace, so wait for the
    watch-folder import to land a measurement for this colour (#838)."""

    def __init__(
        self,
        sid: str,
        timeout: float = _AUTOCAL_BRIDGE_TIMEOUT,
        poll_interval: float = _AUTOCAL_POLL_INTERVAL,
    ) -> None:
        self.sid = sid
        self.timeout = timeout
        self.poll_interval = poll_interval
        # Asks the user to show the right patch; returns False if the run stops.
        self.wait_for_patch: Optional[Callable[[str, str], bool]] = None
        self.cancelled: Callable[[], bool] = lambda: False

    def measure(self, patch: Patch) -> Any:
        import time as _time

        colour = patch.label
        while True:
            session = store.get(self.sid)
            seen_before = len(session.get("cms_measurements", []))
            step = session.get("step")
            response = _trigger_bridge_measure(read_timeout=self.timeout)
            left_tuner = step == "color_tuner" and (
                (_sessions.get(self.sid) or {}).get("step") != step
            )
            if self.cancelled() or left_tuner:
                raise AutocalCancelled
            if not _has_reading(response):
                break
            try:
                measurement = _save_bridge_reading(
                    self.sid, response, step=step, colour=colour
                )
            except PatchMismatch as exc:
                # The meter cannot change the patch (#540): pause for the user.
                if not self.wait_for_patch:
                    raise
                if not self.wait_for_patch(colour, str(exc)):
                    raise AutocalCancelled from exc
                continue
            _maybe_trigger_llm(self.sid, store.get(self.sid))
            return measurement
        deadline = _time.monotonic() + self.timeout
        while _time.monotonic() < deadline:
            if self.cancelled():
                raise AutocalCancelled
            session = store.get(self.sid)
            cms = session.get("cms_measurements", [])
            if len(cms) > seen_before:
                candidate = cms[-1]
                candidate_colour = (candidate.label or "").replace(" 100%", "")
                if candidate_colour == colour:
                    return candidate
                seen_before = len(cms)
            _time.sleep(self.poll_interval)
        raise TimeoutError(
            f"No new {colour} measurement arrived within {self.timeout}s "
            "— check the watch folder is configured and the meter is connected."
        )


def _measurement_to_patch(m: Any) -> Patch:
    r, g, b = m.stimulus_rgb
    return Patch(
        label=m.label or f"RGB({r},{g},{b})",
        r_target=r,
        g_target=g,
        b_target=b,
        meas_xyz=(m.X, m.Y, m.Z),
        meas_yxy=(m.Y, m.x, m.y) if (m.x or m.y) else None,
        kind="grayscale" if r == g == b else "color",
    )


def _session_to_analysis_config(session: Dict[str, Any]) -> AnalysisConfig:
    """Build a calcore ``AnalysisConfig`` from a session dict.

    The ``signal_range`` field comes from the session's HDMI signal-range
    setting (set via ``POST /api/session/<sid>/signal-range`` or defaulting
    to ``"full"`` at session creation — see ``calibrator/session.py:1755``).
    Sessions created before this field was added will fall back to ``"full"``,
    which preserves the previous (incorrect for limited-range, but unchanged)
    analysis behavior.
    """
    mode = session.get("mode") or "SDR"
    calcore_mode = "hdr" if mode in ("HDR10", "Dolby Vision") else "sdr"

    target = session.get("target")
    raw_eotf = (target.eotf if target else "") or ""
    if "PQ" in raw_eotf or "2084" in raw_eotf:
        eotf = "pq"
    elif "1886" in raw_eotf:
        eotf = "bt1886"
    else:
        eotf = "pq" if calcore_mode == "hdr" else "bt1886"

    raw_gamut = (target.gamut if target else "") or ""
    if "2020" in raw_gamut:
        target_space = "bt2020"
    elif "P3" in raw_gamut or "p3" in raw_gamut:
        target_space = "p3d65"
    else:
        target_space = "bt709"

    code_max = 1023 if session.get("code_scale") == "10bit" else 255
    signal_range = session.get("signal_range", "full")

    return AnalysisConfig(
        mode=calcore_mode,
        eotf=eotf,
        target_space=target_space,
        code_max=code_max,
        signal_range=signal_range,
    )


def _run_llm_background(
    sid: str,
    patches: List[Patch],
    cfg: AnalysisConfig,
    phase: str,
    llm_cfg: LLMConfig,
    tv_key: str = "",
    session_step_history: Optional[List[Dict[str, Any]]] = None,
    tv_settings: Optional[TVSettings] = None,
    white_point: Optional[Tuple[float, float]] = None,
    references: Optional[Dict[str, float]] = None,
    expected_patch_count: Optional[int] = None,
) -> None:
    _parsed_ep = urlparse(llm_cfg.endpoint)
    _safe_endpoint = f"{_parsed_ep.scheme}://{_parsed_ep.hostname or ''}{_parsed_ep.path}"
    logger.info(
        "LLM run started  sid=%s phase=%s endpoint=%s model=%s",
        sid,
        phase,
        _safe_endpoint,
        llm_cfg.model,
    )
    _llm_broadcast(
        sid,
        {
            "event": "llm_start",
            "data": {
                "phase": phase,
                "timestamp": datetime.now(timezone.utc)
                .isoformat()
                .replace("+00:00", "Z"),
            },
        },
    )
    try:
        summary = _calcore_analyze(patches, cfg, white_point, **(references or {}))
        summary.expected_patch_count = expected_patch_count

        # Build history block for this TV so the LLM has prior-session context.
        history_block: Optional[str] = None
        if tv_key:
            try:
                hist = _load_history(tv_key, limit=10)
                baseline = _load_baseline(tv_key)
                if hist:
                    history_block = _build_history_block(hist, baseline)
            except Exception:
                logger.warning("Failed to load LLM history for tv_key=%s", tv_key, exc_info=True)
                pass  # history is advisory; never block the main LLM call

        # Inject TV settings schema when the TV model is known (#99)
        tv_schema: Optional[Dict[str, Any]] = None
        if tv_key:
            profile = _get_tv_profile(tv_key)
            if profile and profile.llm_schema:
                tv_schema = profile.llm_schema

        result = _call_llm(
            summary,
            cfg,
            phase,
            llm_cfg,
            history_block=history_block,
            tv_settings=tv_settings,
            tv_schema=tv_schema,
        )
        logger.info(
            "LLM run complete sid=%s phase=%s chars=%d", sid, phase, len(result or "")
        )

        # Attempt to parse structured AdjustmentPlan from the JSON response (#95)
        plan_data: Optional[Dict[str, Any]] = None
        if result:
            plan = _parse_adjustment_plan(result)
            if plan is not None:
                from dataclasses import asdict as _asdict

                plan_data = _asdict(plan)

        _llm_broadcast(
            sid,
            {
                "event": "llm_insight",
                "data": {
                    "phase": phase,
                    "text": result,
                    "plan": plan_data,
                    "timestamp": datetime.now(timezone.utc)
                    .isoformat()
                    .replace("+00:00", "Z"),
                },
            },
        )

        # Fire patch strategy query in the same background thread (low-latency path).
        if session_step_history is not None:
            budget = max(0, 51 - len(patches))  # conservative remaining budget estimate
            strategy = _query_next_patch_strategy(
                summary,
                session_step_history,
                phase,
                budget,
                llm_cfg,
                mode=cfg.mode,
            )
            if strategy is not None:
                _llm_broadcast(
                    sid,
                    {
                        "event": "patch_strategy",
                        "data": {
                            "phase": phase,
                            "focus": strategy.focus,
                            "rationale": strategy.rationale,
                            "add_patches": strategy.add_patches,
                            "skip_patches": strategy.skip_patches,
                            "confidence": strategy.confidence,
                            "auto_apply": strategy.confidence >= 0.6,
                            "timestamp": datetime.now(timezone.utc)
                            .isoformat()
                            .replace("+00:00", "Z"),
                        },
                    },
                )
    except Exception as exc:
        logger.error(
            "LLM run failed  sid=%s phase=%s error=%s", sid, phase, exc, exc_info=True
        )
        _llm_broadcast(sid, {"event": "llm_error", "data": str(exc)})


def _maybe_trigger_llm(sid: str, session: Dict[str, Any]) -> None:
    """Fire a background LLM analysis if the session has LLM configured and measurements."""
    llm_cfg_dict = session.get("llm_config", {})
    endpoint = llm_cfg_dict.get("endpoint", "")
    model = llm_cfg_dict.get("model", "")
    if not (endpoint and model):
        if endpoint:
            _rep = urlparse(endpoint)
            endpoint_repr = f"{_rep.scheme}://{_rep.hostname or ''}{_rep.path}"
        else:
            endpoint_repr = ""
        logger.info(
            "LLM skip  sid=%s reason=not_configured endpoint=%r model=%r",
            sid,
            endpoint_repr,
            model,
        )
        return

    measurements = _get_phase_measurements(session)
    if not measurements:
        logger.info("LLM skip  sid=%s reason=no_measurements", sid)
        return

    patches = [_measurement_to_patch(m) for m in measurements]
    cfg = _session_to_analysis_config(session)
    target = session.get("target")
    white_point = target.white_point_xy if target else None
    llm_cfg = LLMConfig.from_dict(llm_cfg_dict, default_timeout=30.0)
    has_key = bool(llm_cfg_dict.get("api_key"))
    logger.info(
        "LLM trigger  sid=%s step=%s patches=%d has_api_key=%s",
        sid,
        session.get("step", "baseline"),
        len(patches),
        has_key,
    )
    # Reconstruct TVSettings from session if the user supplied slider values (#96)
    tv_settings: Optional[TVSettings] = None
    raw_tv_settings = session.get("tv_settings")
    if raw_tv_settings:
        tv_settings = TVSettings(
            two_point_wb=raw_tv_settings.get("two_point_wb"),
            multipoint_wb=raw_tv_settings.get("multipoint_wb"),
            cms_sliders=raw_tv_settings.get("cms_sliders"),
        )

    threading.Thread(
        target=_run_llm_background,
        args=(sid, patches, cfg, session.get("step", "baseline"), llm_cfg),
        kwargs={
            "tv_key": session.get("tv_key", ""),
            "session_step_history": session.get("llm_step_history", []),
            "tv_settings": tv_settings,
            "white_point": white_point,
            "references": _get_phase_references(session, measurements),
            "expected_patch_count": _get_phase_patch_count(session),
        },
        daemon=True,
    ).start()


@app.get("/api/profiles")
def list_profiles():
    return [{"key": key, "name": profile.name} for key, profile in TV_PROFILES.items()]


@app.post("/api/session")
def create_session(req: CreateSessionReq):
    session = store.create_session(req.tv_key, req.sdr_peak_nits)
    sid = session["id"]
    sd = _prefs.get("session_defaults", {})
    # pattern_generator and signal_range re-derive code_scale via
    # recommended_code_scale(), which only picks "10bit" for HDR modes — with
    # mode still unset at creation that derivation is always "8bit". Apply
    # them first, then honour a configured code_scale default (issue #639):
    # set_code_scale pins an explicit value so mode/range/generator changes
    # cannot silently revert it, while a pref that merely matches the
    # auto-derived recommendation (the shipped "8bit" default) leaves
    # auto-derivation in charge, preserving the HDR10 auto-bump.
    #
    # A default that cannot be applied (e.g. the internally-inconsistent
    # signal_range="limited" + code_scale="10bit" combo) used to be logged and
    # dropped, so the user got a 200 with silently-different effective
    # settings (#673). Each swallow now also records a session warning that
    # surfaces in session_view().
    def _default_failed(key: str, value, exc: Exception) -> None:
        logger.warning("Failed to apply default %s for sid=%s", key, sid, exc_info=True)
        detail = exc.detail if isinstance(exc, HTTPException) else str(exc) or type(exc).__name__
        session["session_warnings"].append(
            f"Default session {key}={value!r} was not applied: {detail}"
        )

    if sd.get("pattern_generator"):
        try:
            session = store.set_pattern_generator(sid, sd["pattern_generator"])
        except Exception as exc:
            _default_failed("pattern_generator", sd["pattern_generator"], exc)
    if sd.get("signal_range"):
        try:
            session = store.set_signal_range(sid, sd["signal_range"])
        except Exception as exc:
            _default_failed("signal_range", sd["signal_range"], exc)
    if sd.get("code_scale") and sd.get("code_scale") != session.get("code_scale"):
        try:
            session = store.set_code_scale(sid, sd["code_scale"])
        except Exception as exc:
            _default_failed("code_scale", sd["code_scale"], exc)
    llm = _effective_llm()
    if llm.get("endpoint") or llm.get("model"):
        llm_cfg = session.setdefault("llm_config", {})
        if llm.get("endpoint") and not llm_cfg.get("endpoint"):
            llm_cfg["endpoint"] = llm["endpoint"]
        if llm.get("model") and not llm_cfg.get("model"):
            llm_cfg["model"] = llm["model"]
    # Persist the finished session exactly once, after defaults were applied.
    # The setters each saved a mid-creation snapshot (or raised before
    # reaching their own save), so without this the disk copy — and every
    # restart/resume loaded through load_sessions — silently lost the
    # warnings this endpoint just recorded (#673 review).
    store.save_session(sid)
    return {
        **_session_view(session),
        "modes": MODE_OPTIONS,
        "sdr_ambient_guide": SDR_AMBIENT_GUIDE,
    }


@app.get("/api/session")
def get_latest_session():
    latest = store.latest_session()
    return None if latest is None else _session_view(latest)


@app.get("/api/session/{sid}")
def get_session(sid: str):
    return _session_view(store.get(sid))


@app.delete("/api/session/{sid}")
def delete_session(sid: str):
    if sid == _watched_session.get():
        _fw_stop()
        _watched_session.set(None)
    store.delete(sid)
    return {"ok": True}


@app.post("/api/session/{sid}/mode")
def select_mode(sid: str, req: SelectModeReq):
    return _session_view(store.select_mode(sid, req.mode, req.sdr_peak_nits))


@app.post("/api/session/{sid}/prepared")
def confirm_prepared(sid: str):
    return _session_view(store.confirm_prepared(sid))


@app.post("/api/session/{sid}/gamma/workflow")
def set_gamma_workflow(sid: str, req: GammaWorkflowReq):
    return _session_view(store.set_gamma_workflow(sid, req.workflow))


@app.post("/api/session/{sid}/signal-range")
def set_signal_range(sid: str, req: SignalRangeReq):
    return _session_view(store.set_signal_range(sid, req.signal_range))


@app.post("/api/session/{sid}/pattern-generator")
def set_pattern_generator(sid: str, req: PatternGeneratorReq):
    return _session_view(store.set_pattern_generator(sid, req.pattern_generator))


@app.post("/api/session/{sid}/code-scale")
def set_code_scale(sid: str, req: CodeScaleReq):
    return _session_view(store.set_code_scale(sid, req.code_scale))


@app.get("/api/dogegen/status")
def dogegen_status(url: Optional[str] = Query(None)):
    return _dogegen_status_payload(url)


@app.post("/api/dogegen/config")
def dogegen_config(req: DogegenConfigReq):
    # Validate everything before applying, so a rejected request changes nothing.
    updates: Dict[str, Any] = {}
    if req.path is not None:
        updates["path"] = req.path.strip()
    if req.resolve_host is not None:
        updates["resolve_host"] = req.resolve_host.strip()
    if req.window_pct is not None:
        if not (1 <= req.window_pct <= 100):
            raise HTTPException(400, "window_pct must be between 1 and 100")
        updates["window_pct"] = int(req.window_pct)
    if req.maxcll is not None:
        if req.maxcll <= 0:
            raise HTTPException(400, "maxcll must be greater than 0")
        updates["maxcll"] = int(req.maxcll)
    agent_url = None
    if req.agent_url is not None:
        agent_url = req.agent_url.strip().rstrip("/")
        if agent_url:
            parsed = urlparse(agent_url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise HTTPException(
                    400, "agent_url must be a valid http(s) URL, e.g. http://192.168.1.50:7071"
                )
    _dogegen_config.update(updates)
    _prefs["dogegen"] = {**_prefs.get("dogegen", {}), **updates}
    if agent_url is not None:
        _dogegen_agent.set(agent_url)
        _prefs["dogegen_agent_url"] = agent_url
    _save_prefs()
    return {"ok": True, **_dogegen_status_payload()}


@app.post("/api/session/{sid}/dogegen/start")
def dogegen_start_for_session(sid: str):
    return _start_dogegen_for_session(store.get(sid))


@app.post("/api/dogegen/stop")
def dogegen_stop():
    return _stop_dogegen()


@app.post("/api/session/{sid}/lightspace-tier")
def set_lightspace_tier(sid: str, req: LightSpaceTierReq):
    return _session_view(store.set_lightspace_tier(sid, req.tier, req.ramp_steps))


@app.post("/api/session/{sid}/grayscale-ramp")
def set_grayscale_ramp(sid: str, req: GrayscaleRampReq):
    return _session_view(store.set_grayscale_ramp(sid, req.ramp_steps))


@app.post("/api/session/{sid}/next")
def next_step(sid: str):
    return _session_view(store.next_step(sid, QG_LUMINANCE_PCT))


@app.post("/api/session/{sid}/prev")
def prev_step(sid: str):
    return _session_view(store.prev_step(sid))


@app.post("/api/session/{sid}/jump")
def jump_to_step(sid: str, req: JumpToStepReq):
    return _session_view(store.jump_to_step(sid, req.step_index))


@app.post("/api/session/{sid}/llm/configure")
def configure_llm(sid: str, req: LlmConfigureReq):
    session = store.get(sid)
    # Validate every field before changing live state, so a rejected request
    # leaves the session and saved preferences untouched.
    if req.temperature is not None and not (0.0 <= req.temperature <= 2.0):
        raise HTTPException(400, "temperature must be between 0.0 and 2.0")
    if req.timeout is not None and req.timeout <= 0:
        raise HTTPException(400, "timeout must be greater than 0")
    llm_cfg = session.setdefault(
        "llm_config",
        {
            "endpoint": "",
            "model": "",
            "api_key": "",
            "temperature": 0.2,
            "timeout": 30.0,
        },
    )

    # Update fields if provided
    if req.endpoint is not None:
        llm_cfg["endpoint"] = req.endpoint.strip()
    if req.model is not None:
        llm_cfg["model"] = req.model.strip()
    if req.api_key is not None:
        llm_cfg["api_key"] = req.api_key
    if req.temperature is not None:
        llm_cfg["temperature"] = req.temperature
    if req.timeout is not None:
        llm_cfg["timeout"] = req.timeout

    configured = bool(llm_cfg.get("endpoint") and llm_cfg.get("model"))

    _save_session(sid)
    # Persist only fields the request explicitly supplied, and never pin an
    # env default that merely rode in via the session seed (#837).
    saved_llm = _prefs.get("llm") if isinstance(_prefs.get("llm"), dict) else {}
    _prefs["llm"] = saved_llm
    changed = False
    for field in ("endpoint", "model"):
        req_value = getattr(req, field)
        if req_value is None:
            continue
        stripped = req_value.strip()
        # Reverting to (or clearing) the env default clears any saved override
        # instead of pinning the env value; a custom value is persisted.
        target = "" if not stripped or stripped == _llm_config.get(field, "") else stripped
        if saved_llm.get(field, "") != target:
            saved_llm[field] = target
            changed = True
    if changed:
        _save_prefs()

    return {
        "configured": configured,
        "model": llm_cfg.get("model", ""),
    }


@app.post("/api/session/{sid}/tv-settings")
def set_tv_settings(sid: str, req: TvSettingsReq):
    """Store current TV hardware slider values in the session for LLM context (#96)."""
    session = store.get(sid)
    session["tv_settings"] = {
        "two_point_wb": req.two_point_wb,
        "multipoint_wb": req.multipoint_wb,
        "cms_sliders": req.cms_sliders,
    }
    _save_session(sid)
    return {"stored": True}


@app.get("/api/session/{sid}/llm/status")
def llm_status(sid: str):
    session = store.get(sid)
    llm_cfg = session.get("llm_config", {})
    configured = bool(llm_cfg.get("endpoint") and llm_cfg.get("model"))
    reachable = False
    error = ""

    if configured:
        reachable, error = _probe_llm(llm_cfg)

    return {
        "configured": configured,
        "reachable": reachable,
        "endpoint": llm_cfg.get("endpoint", ""),
        "model": llm_cfg.get("model", ""),
        "error": error,
    }


@app.post("/api/session/{sid}/llm/probe")
def probe_llm_endpoint(sid: str, req: LlmProbeReq):
    """Probe the given LLM values without persisting them to the session."""
    cfg = {
        "endpoint": req.endpoint.strip(),
        "model": req.model.strip(),
        "api_key": req.api_key,
    }
    reachable, error = _probe_llm(cfg)
    return {
        "configured": bool(cfg["endpoint"] and cfg["model"]),
        "reachable": reachable,
        "model": cfg["model"],
        "error": error,
    }


@app.get("/api/session/{sid}/llm/history-summary")
def llm_history_summary(sid: str):
    session = store.get(sid)
    tv_key = session.get("tv_key", "unknown")
    summary = _history_summary(tv_key)
    history = _load_history(tv_key, limit=3)
    has_finals = any(
        (h.get("wb_final") or h.get("cms_final")) for h in history
    )
    return {
        "tv_key": tv_key,
        "session_count": summary.get("session_count", 0),
        "latest_date": summary.get("latest_date"),
        "latest_post_de": summary.get("latest_post_de"),
        "baseline_post_de": summary.get("baseline_post_de"),
        "has_final_settings": has_finals,
    }


@app.post("/api/session/{sid}/llm/run")
def llm_run(sid: str):
    session = store.get(sid)
    llm_cfg_dict = session.get("llm_config", {})

    if not (llm_cfg_dict.get("endpoint") and llm_cfg_dict.get("model")):
        raise HTTPException(
            400, "LLM not configured; POST /api/session/{sid}/llm/configure first."
        )

    measurements = _get_phase_measurements(session)
    if not measurements:
        raise HTTPException(
            400, "No measurements for the current step; import data before running LLM analysis."
        )

    patches = [_measurement_to_patch(m) for m in measurements]
    cfg = _session_to_analysis_config(session)
    target = session.get("target")
    white_point = target.white_point_xy if target else None
    llm_cfg = LLMConfig.from_dict(llm_cfg_dict, default_timeout=30.0)
    phase_str = session.get("step", "baseline")

    t = threading.Thread(
        target=_run_llm_background,
        args=(sid, patches, cfg, phase_str, llm_cfg),
        kwargs={
            "white_point": white_point,
            "references": _get_phase_references(session, measurements),
            "expected_patch_count": _get_phase_patch_count(session),
        },
        daemon=True,
    )
    t.start()

    return {"status": "running"}


@app.get("/api/session/{sid}/llm/stream")
async def llm_stream(sid: str):
    store.get(sid)  # raises 404 if session doesn't exist
    ev_queue = _llm_subscribe(sid)

    async def _generator():
        try:
            while True:
                try:
                    payload = await asyncio.to_thread(ev_queue.get, timeout=20.0)
                    event_type = payload.get("event", "llm_insight")
                    data = json.dumps(payload.get("data", ""))
                    yield f"event: {event_type}\ndata: {data}\n\n"
                except queue.Empty:
                    yield ": keep-alive\n\n"
        finally:
            _llm_unsubscribe(sid, ev_queue)

    return StreamingResponse(
        _generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ── Gamut feasibility endpoints ───────────────────────────────────────────────


@app.get("/api/session/{sid}/gamut/diagnosis")
def gamut_diagnosis(sid: str):
    """Return a per-primary gamut constraint report for the current CMS measurements."""
    session = store.get(sid)
    cms_meas = session.get("cms_measurements", [])
    if not cms_meas:
        raise HTTPException(
            400, "No CMS measurements in session; import color patches first."
        )
    cfg = _session_to_analysis_config(session)
    patches = [_measurement_to_patch(m) for m in cms_meas]
    target = session.get("target")
    white_point = target.white_point_xy if target else None
    summary = _calcore_analyze(patches, cfg, white_point)
    diagnosis = _assess_gamut_constraints(
        summary.color_rows,
        cfg.target_space,
    )
    return _gamut_diagnosis_to_dict(diagnosis)


@app.post("/api/session/{sid}/gamut/advise")
def gamut_advise(sid: str):
    """Run LLM interpretation of the gamut diagnosis and return plain-English trade-off advice."""
    session = store.get(sid)
    llm_cfg_dict = session.get("llm_config", {})
    if not (llm_cfg_dict.get("endpoint") and llm_cfg_dict.get("model")):
        # Typed-null contract shared by every other LLM-gated endpoint
        # (get_suggested_patches, post_delta_summary, next-settings): return
        # 200 + null + reason, never a 500/400 the first real consumer would
        # have to special-case.
        return {"advice": None, "reason": "LLM not configured"}

    cms_meas = session.get("cms_measurements", [])
    if not cms_meas:
        raise HTTPException(
            400, "No CMS measurements in session; import color patches first."
        )

    cfg = _session_to_analysis_config(session)
    patches = [_measurement_to_patch(m) for m in cms_meas]
    target = session.get("target")
    white_point = target.white_point_xy if target else None
    summary = _calcore_analyze(patches, cfg, white_point)
    diagnosis = _assess_gamut_constraints(summary.color_rows, cfg.target_space)
    diagnosis_text = _format_gamut_diagnosis(diagnosis)

    llm_cfg = LLMConfig.from_dict(llm_cfg_dict, default_timeout=30.0)
    advice = _query_gamut_advice(diagnosis_text, cfg.target_space, llm_cfg)
    return {
        "diagnosis": _gamut_diagnosis_to_dict(diagnosis),
        "advice": advice,
    }


# ── Calibration history endpoints ─────────────────────────────────────────────


@app.get("/api/session/{sid}/history")
def session_history(sid: str):
    """Return the calibration history for this session's TV model."""
    session = store.get(sid)
    tv_key = session.get("tv_key", "")
    if not tv_key:
        return {"session_count": 0, "sessions": [], "baseline": None}
    return {
        **_history_summary(tv_key),
        "sessions": _load_history(tv_key, limit=10),
        "baseline": _load_baseline(tv_key),
    }


# ── Hardware remediation endpoint ─────────────────────────────────────────────


class OsdTranslateReq(BaseModel):
    plan: dict  # AdjustmentPlan dict from LLM


class HardwareEventReq(BaseModel):
    event_type: str
    context: dict = {}
    attempt_count: int = 1
    session_phase: str = ""


@app.post("/api/session/{sid}/osd/translate")
def osd_translate(sid: str, req: OsdTranslateReq):
    """Translate an LLM adjustment plan into step-by-step OSD navigation instructions."""
    session = store.get(sid)
    tv_key = session.get("tv_key", "")

    if not tv_key:
        raise HTTPException(400, "No TV profile selected for this session.")

    tv_profile = _get_tv_profile(tv_key)
    result = _osd_translate(req.plan, tv_profile)
    return result.to_dict()


@app.post("/api/session/{sid}/hardware/remediate")
def hardware_remediate(sid: str, req: HardwareEventReq):
    """Ask the LLM to diagnose a hardware fault and suggest recovery steps."""
    session = store.get(sid)
    llm_cfg_dict = session.get("llm_config", {})
    if not (llm_cfg_dict.get("endpoint") and llm_cfg_dict.get("model")):
        raise HTTPException(400, "LLM not configured.")
    llm_cfg = LLMConfig.from_dict(llm_cfg_dict, default_timeout=20.0, default_temperature=0.0)
    plan = _query_remediation(
        event_type=req.event_type,
        context=req.context,
        attempt_count=req.attempt_count,
        session_phase=req.session_phase or session.get("step", ""),
        llm=llm_cfg,
    )
    if plan is None:
        raise HTTPException(
            503, "LLM remediation query failed or returned unparseable response."
        )
    return plan


# ── CSV import ────────────────────────────────────────────────────────────────


@app.post("/api/session/{sid}/import/zro")
async def import_zro_csv(sid: str, file: UploadFile = File(...)):
    try:
        contents = await file.read()
    except Exception as exc:
        raise HTTPException(400, f"Could not read uploaded file: {exc}") from exc

    if len(contents) > _MAX_UPLOAD_BYTES:
        raise HTTPException(
            413, f"File too large: {len(contents)} bytes (max {_MAX_UPLOAD_BYTES})"
        )

    # Offload blocking, lock-holding disk I/O to the threadpool: this route is
    # `async def` (for `await file.read()`), so unlike plain `def` handlers it
    # is not threadpooled automatically and would otherwise stall the event
    # loop for the duration of the import (#504).
    session, import_meta = await run_in_threadpool(
        store.import_zro_bytes, sid, file.filename, contents
    )
    _maybe_trigger_llm(sid, session)
    return {"session": _session_view(session), "import_summary": import_meta}


_ALLOWED_FORMATS = frozenset({"xyY", "XYZ"})

_FORMAT_NORMALIZE = {
    "xyy": "xyY",
    "xyz": "XYZ",
}


@app.post("/api/session/{sid}/import/generic")
async def import_generic_csv(
    sid: str,
    file: UploadFile = File(...),
    format_: str = Query("xyY", alias="format"),
):
    fmt = _FORMAT_NORMALIZE.get(format_.strip().lower(), format_.strip())
    if fmt not in _ALLOWED_FORMATS:
        raise HTTPException(
            400,
            f"Invalid format '{format_}'; must be 'xyY' or 'XYZ'",
        )

    try:
        contents = await file.read()
    except Exception as exc:
        raise HTTPException(400, f"Could not read uploaded file: {exc}") from exc

    if len(contents) > _MAX_UPLOAD_BYTES:
        raise HTTPException(
            413, f"File too large: {len(contents)} bytes (max {_MAX_UPLOAD_BYTES})"
        )

    # See import_zro_csv above: offload to threadpool so this async route
    # doesn't block the event loop with synchronous, lock-holding disk I/O.
    session, import_meta = await run_in_threadpool(
        store.import_generic_bytes, sid, file.filename, contents, fmt
    )
    _maybe_trigger_llm(sid, session)
    return {"session": _session_view(session), "import_summary": import_meta}


def _history_fingerprint(mode: str, report: Dict[str, Any], wb_final: Dict[str, Any], cms_final: Dict[str, Any]) -> str:
    """Stable hash of everything record_session() stores (#725).

    Repeated GETs of an unchanged report produce the same fingerprint, so
    history is not rewritten; any change in the recorded content does.
    """
    payload = {"mode": mode, "report": report, "wb_final": wb_final, "cms_final": cms_final}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


@app.get("/api/session/{sid}/report")
def get_report(sid: str):
    session = store.get(sid)
    report = _report_payload(session)
    # Record to per-TV calibration history when the report content changes
    # (idempotent via a fingerprint of what was recorded, #725). A boolean
    # flag blocked corrections: after a re-import the history kept the first
    # result. Only record completed sessions — skip sessions that are still
    # in-flight or have no meaningful measurements (they pollute history with
    # null entries).
    completed_steps = {"luminance", "white_balance", "gamma", "report"}
    has_measurements = (
        session.get("post_measurements") and len(session["post_measurements"]) > 0
    )
    if session.get("step") in completed_steps and has_measurements:
        tv_settings = session.get("tv_settings") or {}
        wb_final = {
            "two_point": tv_settings.get("two_point_wb") or {},
            "multipoint": tv_settings.get("multipoint_wb") or {},
        }
        cms_final = tv_settings.get("cms_sliders") or {}
        fingerprint = _history_fingerprint(session.get("mode", ""), report, wb_final, cms_final)
        if session.get("_history_fingerprint") != fingerprint:
            try:
                _record_session(
                    tv_key=session.get("tv_key", "unknown"),
                    session_id=sid,
                    mode=session.get("mode", ""),
                    report=report,
                    wb_final=wb_final,
                    cms_final=cms_final,
                )
                session["_history_fingerprint"] = fingerprint
                store.save_session(sid)
            except Exception:
                logger.warning("Failed to record calibration history for sid=%s", sid, exc_info=True)
                pass  # history recording is non-critical
    return report


@app.get("/api/session/{sid}/report/html")
def get_report_html(sid: str):
    report = _report_payload(store.get(sid))
    return HTMLResponse(_render_report_html(report))


@app.get("/api/session/{sid}/report/pdf")
def get_report_pdf(sid: str):
    report = _report_payload(store.get(sid))
    try:
        pdf_bytes = _render_report_pdf(report)
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc
    tv_slug = "".join(c if c.isalnum() else "_" for c in report.get("tv", "report"))
    filename = f"calibration_{tv_slug}_{sid[:8]}.pdf"
    from fastapi.responses import Response

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ── Before/After Delta Report endpoints (#168) ────────────────────────────────


def _load_session_by_id(sid: str) -> Dict[str, Any]:
    """Load a session from memory or disk. Raises 404 if not found."""
    try:
        return store.get(sid)
    except HTTPException:
        pass
    path = SESSION_STORE_DIR / f"{sid}.json"
    if not path.exists():
        raise HTTPException(404, f"Session not found: {sid}")
    try:
        from calibrator.session import deserialize_session
        data = json.loads(path.read_text(encoding="utf-8"))
        return deserialize_session(data)
    except json.JSONDecodeError as exc:
        # A corrupt/truncated session file (e.g. a crash mid-write, prior to
        # the atomic-write fix) is indistinguishable from a gone session —
        # treat it as not found rather than 500ing the caller. Still log it:
        # a corrupt file on disk is a signal worth someone noticing, even
        # though the client just sees a clean 404.
        logger.warning("Corrupt session file at %s: %s", path, exc)
        raise HTTPException(404, f"Session not found: {sid}")
    except Exception as exc:
        raise HTTPException(500, f"Could not load session {sid}: {exc}") from exc


def _load_compare_side(sid: str, mode: Optional[str] = None) -> Dict[str, Any]:
    """Return report + metadata for one side of a comparison.

    When *mode* is given, prefer the stored (session_id, mode) report snapshot
    so a session that later switched picture mode still compares its earlier
    mode's report. Fall back to the live session only if its mode matches.
    """
    if mode:
        snapshot = _load_report_snapshot(sid, mode)
        if snapshot and isinstance(snapshot.get("report"), dict):
            report = snapshot["report"]
            return {
                "id": snapshot.get("session_id", sid),
                "date": snapshot.get("date") or report.get("date", ""),
                "mode": snapshot.get("mode", mode),
                "tv_key": snapshot.get("tv_key"),
                "report": report,
            }
    session = _load_session_by_id(sid)
    if mode and session.get("mode") != mode:
        raise HTTPException(404, f"No report snapshot for session {sid} in mode {mode}")
    report = _report_payload(session)
    return {
        "id": session.get("id", sid),
        "date": session.get("created_at", report.get("date", "")),
        "mode": session.get("mode", ""),
        "tv_key": session.get("tv_key"),
        "report": report,
    }


def _build_comparison(
    a: str, b: str, a_mode: Optional[str] = None, b_mode: Optional[str] = None
) -> Dict[str, Any]:
    return _comparison_payload_from_reports(
        _load_compare_side(a, a_mode), _load_compare_side(b, b_mode)
    )


@app.get("/api/report/compare")
def get_report_compare(
    a: str,
    b: str,
    format: str = "json",
    a_mode: Optional[str] = None,
    b_mode: Optional[str] = None,
):
    """Compare two sessions side-by-side.

    Query params:
      a: session ID of the baseline/earlier session
      b: session ID of the more recent session
      a_mode / b_mode: optional picture mode selecting the stored
        (session_id, mode) report snapshot for that side
      format: "json" (default) | "html" | "pdf"
    """
    comparison = _build_comparison(a, b, a_mode, b_mode)

    if format == "html":
        return HTMLResponse(_render_comparison_html(comparison))
    if format == "pdf":
        try:
            pdf_bytes = _render_comparison_pdf(comparison)
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from exc
        from fastapi.responses import Response
        filename = f"comparison_{a[:8]}_vs_{b[:8]}.pdf"
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    return comparison


_HISTORY_COMPUTED_METRIC_KEYS = {
    "post_grayscale_avg_de",
    "gamma_avg",
    "wb_avg_de",
    "cms_avg_de",
}


def _metrics_from_report(report: Dict[str, Any]) -> Dict[str, Optional[float]]:
    return {
        "post_grayscale_avg_de": (report.get("post_cal") or {}).get("avg_de"),
        "gamma_avg": (report.get("gamma") or {}).get("avg_gamma"),
        "wb_avg_de": (report.get("white_balance") or {}).get("avg_de"),
        "cms_avg_de": (report.get("color_tuner") or {}).get("avg_de"),
        "peak_luminance": report.get("peak_luminance"),
    }


def _compute_metrics_from_session(
    session_id: str, mode: Optional[str] = None
) -> Dict[str, Optional[float]]:
    """Load a session and compute metrics from its report payload.

    Returns None values if the session cannot be loaded or has no target.
    When *mode* is given and differs from the loaded session's mode, returns
    {} — the session file now holds a different picture mode (a mode switch
    clears the readings), and its metrics must not backfill this entry.
    """
    try:
        session = _load_session_by_id(session_id)
        if mode and session.get("mode") and session["mode"] != mode:
            return {}
        return _metrics_from_report(_report_payload(session))
    except Exception:
        logger.warning(
            "Failed to compute metrics for session %s", session_id, exc_info=True
        )
        return {
            "post_grayscale_avg_de": None,
            "gamma_avg": None,
            "wb_avg_de": None,
            "cms_avg_de": None,
            "peak_luminance": None,
        }


def _history_entry_metrics(
    entry: Dict[str, Any], tv_key: str, is_baseline: bool = False
) -> Dict[str, Optional[float]]:
    """Return computed metrics for a history entry.

    Uses stored values if available; otherwise computes from the session's report payload
    and writes back to the history store so recomputation is avoided on subsequent loads.

    Args:
        entry: History or baseline entry dict
        tv_key: TV profile key for write-back
        is_baseline: Whether this is a baseline entry (uses different write-back path)

    Returns:
        Dict of metric values, computed if necessary.
    """
    metrics = {
        "post_grayscale_avg_de": entry.get("post_grayscale_avg_de"),
        "gamma_avg": entry.get("gamma_avg"),
        "wb_avg_de": entry.get("wb_avg_de"),
        "cms_avg_de": entry.get("cms_avg_de"),
        "peak_luminance": entry.get("peak_luminance"),
    }

    # Only trigger recomputation for computed metrics, not peak_luminance
    if any(metrics.get(k) is None for k in _HISTORY_COMPUTED_METRIC_KEYS):
        session_id = entry.get("session_id")
        if not session_id:
            return metrics

        mode = entry.get("mode") or ""
        snapshot = _load_report_snapshot(session_id, mode) if mode else None
        if snapshot and isinstance(snapshot.get("report"), dict):
            # Prefer the stored report snapshot: the live session file may
            # now hold a later run in the same mode.
            computed = _metrics_from_report(snapshot["report"])
        else:
            computed = _compute_metrics_from_session(session_id, mode=entry.get("mode"))
        newly_filled: Dict[str, Optional[float]] = {}
        for key, value in computed.items():
            if metrics.get(key) is None and value is not None:
                metrics[key] = value
                newly_filled[key] = value

        # Write-back computed values to history store (best effort). Only write
        # back keys we actually filled in — entry.update()/baseline.update()
        # overwrite unconditionally, so passing the full `computed` dict here
        # would clobber stored non-None values with None whenever computation
        # partially or fully fails (e.g. the session file is gone). Skip the
        # write-back entirely when there's nothing new to persist.
        if newly_filled:
            try:
                if is_baseline:
                    _update_baseline(tv_key, newly_filled)
                else:
                    _update_history_entry(
                        tv_key, session_id, newly_filled, mode=entry.get("mode")
                    )
            except Exception:
                logger.warning(
                    "Failed to write-back metrics for session %s", session_id, exc_info=True
                )

    return metrics


@app.get("/api/report/history/{tv_key}")
def get_report_history(tv_key: str, limit: int = 20):
    """Return past calibration sessions for a TV as lightweight summaries.

    Used by the frontend comparison page to let users pick two sessions to compare.
    Full report data is fetched via GET /api/report/compare?a=...&b=...
    Returns the baseline (if any) followed by sessions from most-recent to oldest.
    """
    if limit < 1 or limit > 100:
        raise HTTPException(400, "limit must be between 1 and 100")

    history = _load_history(tv_key, limit=limit)
    baseline = _load_baseline(tv_key)

    sessions = []
    if baseline:
        metrics = _history_entry_metrics(baseline, tv_key, is_baseline=True)
        sessions.append({
            "session_id": baseline.get("session_id"),
            "date": baseline.get("date"),
            "mode": baseline.get("mode"),
            "is_baseline": True,
            "avg_de": metrics["post_grayscale_avg_de"],
            "peak_luminance": metrics["peak_luminance"],
            "gamma_avg": metrics["gamma_avg"],
            "wb_avg_de": metrics["wb_avg_de"],
            "cms_avg_de": metrics["cms_avg_de"],
        })

    for entry in history:
        metrics = _history_entry_metrics(entry, tv_key)
        sessions.append({
            "session_id": entry.get("session_id"),
            "date": entry.get("date"),
            "mode": entry.get("mode"),
            "is_baseline": False,
            "avg_de": metrics["post_grayscale_avg_de"],
            "peak_luminance": metrics["peak_luminance"],
            "gamma_avg": metrics["gamma_avg"],
            "wb_avg_de": metrics["wb_avg_de"],
            "cms_avg_de": metrics["cms_avg_de"],
        })

    return {"tv_key": tv_key, "sessions": sessions}


@app.post("/api/report/compare/delta_summary")
def post_delta_summary(
    a: str,
    b: str,
    a_mode: Optional[str] = None,
    b_mode: Optional[str] = None,
):
    """Generate an LLM-authored plain-language delta summary for two sessions.

    Returns {"summary": "<prose paragraph>"} or {"summary": null} if no LLM is configured.
    Uses the LLM configuration from session B.
    """
    comparison = _build_comparison(a, b, a_mode, b_mode)
    sessions = []
    for sid in (b, a):
        try:
            sessions.append(_load_session_by_id(sid))
        except HTTPException:
            pass

    llm_cfg_dict = next(
        (s.get("llm_config") for s in sessions if s.get("llm_config")), {}
    )
    if not (llm_cfg_dict.get("endpoint") and llm_cfg_dict.get("model")):
        return {"summary": None, "reason": "LLM not configured"}

    llm_cfg = LLMConfig.from_dict(llm_cfg_dict, default_temperature=float(llm_cfg_dict.get("temperature", 0.3)), default_timeout=45.0)
    summary_text = _query_delta_summary(
        comparison["session_a"]["report"],
        comparison["session_b"]["report"],
        comparison["deltas"],
        llm_cfg,
    )
    return {"summary": summary_text, "deltas": comparison["deltas"]}


# ── Suggested patches endpoint (#173) ─────────────────────────────────────────


@app.get("/api/session/{sid}/suggested-patches")
def get_suggested_patches(sid: str, budget: int = 30):
    """Return an LLM-optimized patch list based on current measurement residuals.

    Analyzes per-patch ΔE from the current step's measurements (see
    ``get_phase_measurements``) and asks the LLM to
    recommend denser sampling where error is highest.  budget caps the total
    patch count (default 30, configurable via query param).

    Returns {"optimization": {...}} with patches list, rationale, confidence,
    and auto_apply flag.  Returns {"optimization": null} if LLM is not configured.
    """
    if budget < 1 or budget > 200:
        raise HTTPException(400, "budget must be between 1 and 200")

    session = store.get(sid)

    measurements = _get_phase_measurements(session)
    if not measurements:
        raise HTTPException(400, "No measurements for the current step; import data first.")

    llm_cfg_dict = session.get("llm_config", {})
    if not (llm_cfg_dict.get("endpoint") and llm_cfg_dict.get("model")):
        return {"optimization": None, "reason": "LLM not configured"}

    cfg = _session_to_analysis_config(session)
    patches_core = [_measurement_to_patch(m) for m in measurements]
    target = session.get("target")
    white_point = target.white_point_xy if target else None
    summary = _calcore_analyze(
        patches_core, cfg, white_point, **_get_phase_references(session, measurements)
    )

    llm_cfg = LLMConfig.from_dict(llm_cfg_dict, default_timeout=60.0)
    phase = session.get("step", "baseline")
    optimization = _query_patch_optimization(
        summary.grayscale_rows,
        summary.color_rows,
        phase=phase,
        patch_budget=budget,
        llm=llm_cfg,
        code_max=cfg.code_max,
    )

    if optimization is None:
        return {"optimization": None, "reason": "LLM returned no result"}

    return {"optimization": optimization.to_dict()}


# ── Predicted settings endpoint (#335) ────────────────────────────────────────


@app.get("/api/session/{sid}/predicted-settings")
def get_predicted_settings(sid: str, phase: Optional[str] = None):
    """Return LLM-predicted starting settings for the current calibration step.

    Uses prior-session history (wb_final/cms_final) and TV settings schema to
    produce a warm-start recommendation.  Returns null when LLM is not configured.

    Query params:
        phase: override the current step (default: session.step or "baseline")

    Returns {"predicted": {...} | null, "reason": "<string when null>"}.
    """
    session = store.get(sid)
    if session is None:
        raise HTTPException(status_code=404, detail="session not found")

    llm_cfg_dict = session.get("llm_config", {})
    if not (llm_cfg_dict.get("endpoint") and llm_cfg_dict.get("model")):
        return {"predicted": None, "reason": "LLM not configured"}

    tv_key = session.get("tv_key", "unknown")
    mode = session.get("mode")
    # Load all entries before applying the warm-start window so mode filtering
    # cannot hide older same-mode sessions behind other modes.
    history = _load_history(tv_key, limit=None)
    if mode:
        history = [entry for entry in history if entry.get("mode") == mode]
    history = history[:10]
    baseline = _load_baseline(tv_key)

    tv_schema: Optional[Dict[str, Any]] = None
    if tv_key:
        profile = _get_tv_profile(tv_key)
        if profile and profile.llm_schema:
            tv_schema = profile.llm_schema

    llm_cfg = LLMConfig.from_dict(llm_cfg_dict, default_timeout=45.0)
    predicted = _predict_initial_settings(
        phase=phase or session.get("step", "baseline"),
        history=history,
        baseline=baseline,
        tv_schema=tv_schema,
        llm=llm_cfg,
        mode=mode,
    )

    if predicted is None:
        return {"predicted": None, "reason": "LLM returned no result"}

    return {"predicted": predicted.to_dict()}


# The bridge measures a sequence patch by patch and only replies at the end, so
# patches are sent in small batches: a failure keeps what was already measured.
_ZRO_SEQUENCE_BATCH = 5
# Read-timeout allowance per patch; above the bridge's 20 s argyll_timeout_s default.
_ZRO_PATCH_ALLOWANCE_S = 25.0
_ZRO_CONNECT_TIMEOUT_S = 5.0


def _checked_reading(result: Dict[str, Any]) -> Dict[str, Any]:
    """Fail a result whose XYZ reading is incomplete or not finite.

    A result that already failed keeps the bridge's error and loses any reading.
    """
    keys = ("X", "Y", "Z", "x", "y")
    if not any(k in result for k in keys):
        return result
    stripped = {k: v for k, v in result.items() if k not in keys}
    if not result.get("ok"):
        return stripped
    values = [result.get(k) for k in keys]
    if all(type(v) in (int, float) and math.isfinite(v) for v in values):
        return result
    return {
        **stripped,
        "ok": False,
        "error": "Meter returned an invalid reading",
    }


def _send_patch_sequence(
    url: str,
    patches: List[Dict[str, Any]],
    cancelled: Optional[Callable[[], bool]] = None,
    on_batch: Optional[Callable[[List[Dict[str, Any]]], None]] = None,
) -> Tuple[List[Dict[str, Any]], Optional[Exception]]:
    """Measure ``patches`` on the ZRO bridge batch by batch.

    Returns the results gathered so far (``index`` relative to the whole
    sequence) and the exception that stopped the run, or None.  ``cancelled``
    is polled before each batch; ``on_batch`` gets each batch's results.
    """
    results: List[Dict[str, Any]] = []
    # An empty sequence is still sent once so the bridge can reject it.
    for start in range(0, max(len(patches), 1), _ZRO_SEQUENCE_BATCH):
        if cancelled and cancelled():
            break
        batch = patches[start:start + _ZRO_SEQUENCE_BATCH]
        timeout = httpx.Timeout(
            _ZRO_PATCH_ALLOWANCE_S * max(len(batch), 1),
            connect=_ZRO_CONNECT_TIMEOUT_S,
        )
        try:
            resp = httpx.post(
                f"{url}/measure/sequence", json={"patches": batch}, timeout=timeout,
            )
            resp.raise_for_status()
            batch_results = [
                _checked_reading({
                    **r, "index": start + (r["index"] if isinstance(r.get("index"), int) else i),
                })
                for i, r in enumerate(resp.json()["results"])
            ]
        except Exception as exc:
            return results, exc
        results.extend(batch_results)
        if on_batch:
            on_batch(batch_results)
    return results, None


def _patch_sequence_error(url: str, exc: Exception) -> Tuple[int, str]:
    """HTTP status and message for a failed bridge sequence batch."""
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        return 502, f"Cannot reach ZRO Bridge at {url} — is start.bat running on the Windows PC?"
    if isinstance(exc, httpx.TimeoutException):
        return 504, "ZRO Bridge timed out while measuring — check the meter connection."
    if isinstance(exc, httpx.HTTPStatusError):
        return 502, f"ZRO Bridge error: {exc.response.text}"
    return 500, f"ZRO Bridge proxy error: {exc}"


@app.post("/api/session/{sid}/suggested-patches/run")
def run_suggested_patches(sid: str, body: RunPatchesReq, request: Request):
    """Forward a patch sequence to the ZRO bridge for measurement.

    Body: {"patches": [{nits, r, g, b, priority, label}, ...]}
    Sends the patches to {_zro_bridge_url}/measure/sequence in small batches.
    The ZRO bridge must support arbitrary patch sequences (not just fixed grids).

    Returns {"accepted", "succeeded", "results", "complete", "error"}.  When a
    later batch fails, ``complete`` is false, ``error`` says why and ``results``
    holds the patches measured before it.  XYZ readings are saved on the session
    but not analysed.  A failure with nothing measured is
    an HTTP error (502, 504 on timeout, or 500).
    """
    url = _zro_bridge.get()
    if not url:
        raise HTTPException(
            400,
            'ZRO Bridge URL not configured. Set ZRO_BRIDGE_URL env var or POST /api/zro/bridge/config.',
        )
    if len(body.patches) > 200:
        raise HTTPException(400, "Patch sequence too long (max 200).")

    # RGB codes are session-scale values, not fixed 8-bit (#732): validate
    # against the session's code scale instead of silently clamping.
    session = store.get(sid)
    code_max = 1023 if session.get("code_scale") == "10bit" else 255
    for i, p in enumerate(body.patches):
        for name, v in (("r", p.r), ("g", p.g), ("b", p.b)):
            if not 0 <= v <= code_max:
                raise HTTPException(
                    400,
                    f"Patch {i} {name}={v} out of range 0-{code_max} "
                    f"for this session's code scale.",
                )

    patches_dict = [p.model_dump() for p in body.patches]
    # Stop sending batches once the caller has gone, so the meter is freed.
    results, failure = _send_patch_sequence(
        url, patches_dict, cancelled=lambda: anyio.from_thread.run(request.is_disconnected),
        on_batch=lambda batch: store.add_sequence_readings(sid, batch),
    )
    error = None
    if failure is not None:
        status, error = _patch_sequence_error(url, failure)
        if not results:
            raise HTTPException(status, error)
        logger.warning(
            "Patch sequence stopped after %d of %d: %s", len(results), len(patches_dict), error,
        )
    return {
        "accepted": len(patches_dict),
        "succeeded": sum(1 for r in results if r.get("ok")),
        "results": results,
        "complete": len(results) == len(patches_dict),
        "error": error,
    }


# ── Adaptive repass endpoint (#166) ────────────────────────────────────────────

REPASS_ACTIONS = ("accept", "repatch", "ceiling")


class RepassReq(BaseModel):
    """LLM pass-decision result to drive the repass state transition."""
    action: Literal["accept", "repatch", "ceiling"]
    patches: List[str] = []
    reason: str = ""
    ceiling_reason: Optional[str] = None

    @field_validator("action")
    @classmethod
    def _validate_repass_action(cls, v: str) -> str:
        """Reject unknown actions with a typed 4xx, not a silent state change (#659)."""
        if v not in REPASS_ACTIONS:
            raise ValueError(
                f"unknown repass action {v!r}; expected one of: "
                f"{', '.join(REPASS_ACTIONS)}"
            )
        return v


_REPATCH_CHANNEL_MASKS = {
    "red": (True, False, False),
    "green": (False, True, False),
    "blue": (False, False, True),
    "cyan": (False, True, True),
    "magenta": (True, False, True),
    "yellow": (True, True, False),
}


def _label_to_rgb(label: str, signal_range: str, code_scale: str = "8bit") -> Optional[List[int]]:
    """Convert a patch label to RGB code values for ZRO bridge dispatch.

    Parses "<color> [level%]" (e.g. "Red 75%") by scaling the colour's
    channels between the range's black and white codes, and accepts bare
    r,g,b triplets. Returns None for labels that cannot be parsed so the
    caller skips and reports them instead of guessing (#733).
    """
    import re
    label_lower = label.lower().strip()

    inner = label_lower
    if inner.startswith("rgb(") and inner.endswith(")"):
        inner = inner[4:-1]
    parts = [p.strip() for p in inner.split(",")]
    if len(parts) == 3 and all(re.fullmatch(r"\d+", p) for p in parts):
        rgb = [int(p) for p in parts]
        code_max = 1023 if code_scale == "10bit" else 255
        return rgb if all(v <= code_max for v in rgb) else None

    black, white = _cv(0, signal_range, code_scale), _cv(100, signal_range, code_scale)
    color_match = re.search(
        r"\b(black|white|red|green|blue|cyan|magenta|yellow)\b", label_lower
    )
    pct_match = re.search(r"(\d+(?:\.\d+)?)\s*%", label_lower)
    if not color_match and not pct_match:
        return None

    if not color_match:
        gray = round(
            black
            + min(100.0, max(0.0, float(pct_match.group(1)))) / 100 * (white - black)
        )
        return [gray, gray, gray]

    name = color_match.group(1)
    if name in ("black", "white"):
        # "Black"/"White" map to the range codes; a level suffix scales gray.
        base = white if name == "white" else black
        if pct_match:
            base = round(
                black
                + min(100.0, max(0.0, float(pct_match.group(1)))) / 100
                * (white - black)
            )
        return [base, base, base]

    level = white
    if pct_match:
        level = round(
            black
            + min(100.0, max(0.0, float(pct_match.group(1)))) / 100 * (white - black)
        )
    return [level if mask else black for mask in _REPATCH_CHANNEL_MASKS[name]]


@app.post("/api/session/{sid}/repass")
def post_repass(sid: str, req: RepassReq):
    """Apply an LLM pass-decision to the session state machine."""
    session = store.get(sid)
    signal_range = session.get("signal_range", "full")
    code_scale = session.get("code_scale", "8bit")

    session = store.repass(
        sid=sid, action=req.action, patches=req.patches,
        reason=req.reason, ceiling_reason=req.ceiling_reason,
    )

    # store.repass can downgrade a repatch to a ceiling once the phase's
    # budget is spent (#734); dispatch and answer from the effective decision,
    # not the caller's requested action.
    decision = session.get("repass_decision", {})
    effective_action = decision.get("action", req.action)

    dogegen_dispatched = False
    skipped_labels: List[str] = []
    if effective_action == "repatch" and req.patches:
        patches_for_bridge = []
        for label in req.patches:
            rgb = _label_to_rgb(label, signal_range, code_scale)
            if rgb is None:
                skipped_labels.append(label)
                continue
            patches_for_bridge.append({
                "r": rgb[0], "g": rgb[1], "b": rgb[2],
                "label": label, "nits": 100.0,
            })
        bridge_url = _zro_bridge.get()
        if patches_for_bridge and bridge_url:
            sent, failure = _send_patch_sequence(
                bridge_url, patches_for_bridge,
                on_batch=lambda batch: store.add_sequence_readings(sid, batch),
            )
            if failure is None:
                dogegen_dispatched = True
            else:
                logger.warning(
                    "Failed to dispatch repatch patches to ZRO Bridge after %d of %d: %s",
                    len(sent), len(patches_for_bridge), failure,
                )

    return {
        "session": _session_view(session),
        "decision": {
            "action": effective_action, "patches": req.patches,
            "reason": decision.get("reason", req.reason),
            # ceiling_reason describes a ceiling decision only; the stored
            # record is updated in place, so echo the request for accept and
            # repatch instead of leaking an earlier ceiling's reason (#734).
            "ceiling_reason": (
                decision.get("ceiling_reason")
                if effective_action == "ceiling"
                else req.ceiling_reason
            ),
            "repass_count": session.get("repass_count", 0),
            "dogegen_dispatched": dogegen_dispatched,
            "skipped_labels": skipped_labels,
        },
    }


# ── Adaptive pass-decision endpoint (#166) ─────────────────────────────────────

class PassDecisionReq(BaseModel):
    measurements: List[Dict[str, Any]]
    # Deprecated: kept so older clients keep parsing. The server now derives
    # the repass count from session state (per-phase, #645) and ignores this.
    repass_count: int = 0


@app.post("/api/session/{sid}/pass-decision")
def post_pass_decision(sid: str, req: PassDecisionReq):
    """Evaluate measurement residuals and decide: accept, repatch, or ceiling.

    Returns {"action": "accept"|"repatch"|"ceiling", "patches": [...], "reason": "...", "confidence": 0.0, "repass_count": N}.

    The repass count handed to the LLM is the *current phase's* spent budget
    (#645), derived from session state, not the caller-supplied field.
    """
    session = store.get(sid)
    # #645: the ceiling decision is per-phase; count only the re-measures
    # charged to the measurement phase this decision belongs to.
    phase_step = session.get("step", "post_grayscale")
    phase_repass_count = _repass_phase_used(session, phase_step)
    llm_cfg_dict = session.get("llm_config", {})
    if not (llm_cfg_dict.get("endpoint") and llm_cfg_dict.get("model")):
        return {"action": "accept", "reason": "LLM not configured", "confidence": 1.0, "repass_count": phase_repass_count}

    llm_cfg = LLMConfig.from_dict(llm_cfg_dict, default_timeout=45.0, default_temperature=0.0)

    target = session.get("target")
    target_gamma = target.gamma if target else 2.2
    # Same reference peak the submitted ΔE/gamma values were scored against (#723).
    target_peak = (
        _scoring_target_for_step(session, target, phase_step).peak_luminance_nits
        if target
        else 120.0
    )
    target_wp = list(target.white_point_xy) if target else [0.3127, 0.3290]
    target_gamut = target.gamut if target else "bt709"

    decision = _query_pass_decision(
        measurements=req.measurements,
        phase=phase_step,
        signal_range=session.get("signal_range", "full"),
        code_scale=session.get("code_scale", "8bit"),
        target_gamma=target_gamma,
        target_peak_nits=target_peak,
        target_white_point=target_wp,
        target_gamut=target_gamut,
        llm=llm_cfg,
        repass_count=phase_repass_count,
    )

    if decision is None:
        return {"action": "accept", "reason": "LLM unavailable", "confidence": 1.0, "repass_count": phase_repass_count}

    return {
        "action": decision.action,
        "patches": decision.patches,
        "reason": decision.reason,
        "confidence": decision.confidence,
        "repass_count": decision.repass_count,
        "ceiling_reason": decision.ceiling_reason,
    }


# ── Convergence-aware next-settings endpoint (#337) ────────────────────────────


@app.post("/api/session/{sid}/next-settings")
def post_next_settings(sid: str):
    """Predict the next round of settings, aware of convergence trend and round cap.

    Reads the adjustment rounds recorded on the session, assesses convergence
    against the TV's quality-gate thresholds, and either short-circuits
    (converged → ``verify``; round cap reached or stalled → ``ceiling``) or asks
    the LLM for damped next-round deltas.  When the LLM produces new deltas, this
    round's residual + suggestions are recorded so the next call can measure
    whether they actually converged.

    Returns {"next_settings": {...} | null, "reason": "<string when null>"}.
    """
    session = store.get(sid)

    measurements = _get_phase_measurements(session)
    if not measurements:
        raise HTTPException(400, "No measurements for the current step; import data first.")

    llm_cfg_dict = session.get("llm_config", {})
    if not (llm_cfg_dict.get("endpoint") and llm_cfg_dict.get("model")):
        return {"next_settings": None, "reason": "LLM not configured"}

    cfg = _session_to_analysis_config(session)
    patches_core = [_measurement_to_patch(m) for m in measurements]
    target = session.get("target")
    white_point = target.white_point_xy if target else None
    summary = _calcore_analyze(
        patches_core, cfg, white_point, **_get_phase_references(session, measurements)
    )
    summary.expected_patch_count = _get_phase_patch_count(session)
    step_complete, incomplete_detail = _get_phase_completeness(session)

    phase = session.get("step", "baseline")
    target_gamma = target.gamma if target else None

    # Reuse the per-TV quality-gate thresholds as convergence targets (#166).
    profile = _get_tv_profile(session.get("tv_key", ""))
    thresholds: Optional[Dict[str, Any]] = None
    tv_schema: Optional[Dict[str, Any]] = None
    if profile:
        if getattr(profile, "quality_gate_thresholds", None):
            thresholds = profile.quality_gate_thresholds
        if profile.llm_schema:
            tv_schema = profile.llm_schema

    # Reconstruct current TV slider values when supplied (#96).
    tv_settings: Optional[TVSettings] = None
    raw_tv_settings = session.get("tv_settings")
    if raw_tv_settings:
        tv_settings = TVSettings(
            two_point_wb=raw_tv_settings.get("two_point_wb"),
            multipoint_wb=raw_tv_settings.get("multipoint_wb"),
            cms_sliders=raw_tv_settings.get("cms_sliders"),
        )

    # Per-phase round accounting (#731): only rounds recorded for the phase
    # being requested count toward its budget and stall detection; legacy
    # rounds without a phase are ignored.
    prior_rounds = [
        r
        for r in session.get("llm_adjustment_rounds", [])
        if r.get("phase") == phase
    ]

    llm_cfg = LLMConfig.from_dict(
        llm_cfg_dict, default_timeout=45.0, default_temperature=0.0
    )
    prediction = _predict_next_settings(
        summary,
        cfg,
        phase,
        llm_cfg,
        prior_rounds=prior_rounds,
        thresholds=thresholds,
        tv_settings=tv_settings,
        tv_schema=tv_schema,
        target_gamma=target_gamma,
        step_complete=step_complete,
        incomplete_detail=incomplete_detail or None,
    )

    if prediction is None:
        return {"next_settings": None, "reason": "LLM returned no result"}

    # Only a round that produced new deltas to apply advances the loop counter;
    # converged/ceiling short-circuits have no deltas and end the loop.
    if prediction.source == "llm":
        store.record_adjustment_round(
            sid,
            residual={
                "avg_de": prediction.convergence.get("avg_de"),
                "max_de": prediction.convergence.get("max_de"),
                "gamma": prediction.convergence.get("gamma_deviation"),
                "pq_error": prediction.convergence.get("pq_error"),
            },
            suggested=prediction.adjustments,
            phase=phase,
        )

    return {"next_settings": prediction.to_dict()}


def _adb_call(
    fn: Callable[..., Dict[str, Any]],
    *args: Any,
    map_value_error: bool = False,
    check_ok: bool = True,
    failure_prefix: str = "ADB command failed",
    ok_false_exempt: Optional[Callable[[Dict[str, Any]], bool]] = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    """Call an ``_adb`` function and map its failure modes to HTTP errors.

    ``ValueError`` maps to 400 only when ``map_value_error`` is set; the
    other endpoints historically surfaced it as a 500, so that is kept.
    A falsy ``result["ok"]`` maps to 502 unless ``check_ok`` is off or
    ``ok_false_exempt`` accepts the result (the push endpoint passes
    structured ``adb failed to execute:`` results through as 200).
    """
    try:
        result = fn(*args, **kwargs)
    except ValueError as exc:
        if map_value_error:
            raise HTTPException(400, str(exc)) from exc
        raise HTTPException(500, f"ADB error: {exc}") from exc
    except Exception as exc:
        raise HTTPException(500, f"ADB error: {exc}") from exc
    if check_ok and not result["ok"] and not (
        ok_false_exempt is not None and ok_false_exempt(result)
    ):
        raise HTTPException(
            502, f"{failure_prefix}: {result['stderr'] or result['stdout']}"
        )
    return result


@app.get("/api/adb/status")
def adb_status(device: Optional[str] = None):
    return _adb_call(_adb.get_adb_status, device=device, check_ok=False)


@app.post("/api/adb/cms/push")
def adb_cms_push(device: Optional[str] = None):
    # Execution errors are structured results; other push failures retain 502.
    return _adb_call(
        _adb.push_cms_tool,
        device=device,
        failure_prefix="Push failed",
        ok_false_exempt=lambda result: (result["stderr"] or "").startswith(
            "adb failed to execute:"
        ),
    )


@app.post("/api/adb/cms/set")
def adb_cms_set(req: AdbCmsSetReq):
    return _adb_call(
        _adb.set_cms_value,
        channel=req.channel,
        control=req.control,
        value=req.value,
        device=req.device,
        map_value_error=True,
    )


@app.post("/api/adb/cms/adjust")
def adb_cms_adjust(req: AdbCmsAdjustReq):
    return _adb_call(
        _adb.adjust_cms_value,
        channel=req.channel,
        control=req.control,
        delta=req.delta,
        device=req.device,
        map_value_error=True,
    )


@app.post("/api/adb/cms/get")
def adb_cms_get(req: AdbCmsGetReq):
    return _adb_call(
        _adb.get_cms_value,
        channel=req.channel,
        control=req.control,
        device=req.device,
        map_value_error=True,
    )


@app.get("/api/adb/cms/all")
def adb_cms_get_all(device: Optional[str] = None):
    return _adb_call(_adb.get_all_cms_values, device=device)


@app.post("/api/adb/cms/reset")
def adb_cms_reset(device: Optional[str] = None):
    return _adb_call(_adb.reset_cms, device=device)


@app.post("/api/adb/picture/set")
def adb_picture_set(req: AdbPictureSetReq):
    return _adb_call(
        _adb.set_picture_control,
        control=req.control,
        value=req.value,
        device=req.device,
        map_value_error=True,
    )


@app.post("/api/adb/picture/get")
def adb_picture_get(req: AdbPictureGetReq):
    return _adb_call(
        _adb.get_picture_control,
        control=req.control,
        device=req.device,
        map_value_error=True,
    )


_ZRO_BRIDGE_TIMEOUT = 5.0


@app.get("/api/zro/bridge/status")
@app.get("/api/bridge/status")
def zro_bridge_status(url: Optional[str] = Query(None)):
    target_url = url if (url is not None and url.strip()) else _zro_bridge.get()
    if not target_url:
        return {
            "configured": False,
            "url": None,
            "ok": False,
            "error": "ZRO Bridge URL not configured",
        }
    try:
        resp = httpx.get(f"{target_url}/status", timeout=_ZRO_BRIDGE_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
        return {"configured": True, "url": target_url, "ok": True, **data}
    except httpx.ConnectError:
        return {
            "configured": True,
            "url": target_url,
            "ok": False,
            "error": "Cannot reach ZRO Bridge — is start.bat running on the Windows PC?",
        }
    except Exception as exc:
        return {
            "configured": True,
            "url": target_url,
            "ok": False,
            "error": str(exc),
        }


@app.post("/api/zro/bridge/config")
@app.post("/api/bridge/url")
def zro_bridge_config(body: ZroBridgeConfigBody):
    raw = body.url
    stripped = raw.strip()
    if not stripped:
        if raw == "":
            _zro_bridge.set("")
            _prefs["bridge_url"] = ""
            _save_prefs()
            return {"ok": True, "url": ""}
        raise HTTPException(400, "bridge_url must be a valid http(s) URL, e.g. http://192.168.1.50:7070")
    url = stripped.rstrip("/")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(400, "bridge_url must be a valid http(s) URL, e.g. http://192.168.1.50:7070")
    _zro_bridge.set(url)
    _prefs["bridge_url"] = url
    _save_prefs()
    return {"ok": True, "url": _zro_bridge.get()}


@app.get("/api/zro/bridge/instruments")
def zro_bridge_instruments():
    """List meters the bridge's ArgyllCMS backend currently detects (#531)."""
    url = _zro_bridge.get()
    if not url:
        raise HTTPException(400, "ZRO Bridge URL not configured.")
    try:
        resp = httpx.get(f"{url}/instruments", timeout=_ZRO_BRIDGE_TIMEOUT)
        resp.raise_for_status()
        return resp.json()
    except httpx.ConnectError as exc:
        raise HTTPException(
            502, "Cannot reach ZRO Bridge — is start.bat running on the Windows PC?"
        ) from exc
    except httpx.HTTPStatusError as exc:
        raise HTTPException(exc.response.status_code, exc.response.text) from exc


@app.post("/api/zro/bridge/instrument")
def zro_bridge_select_instrument(body: ZroBridgeInstrumentBody):
    """
    Persist the selected ArgyllCMS meter, CCMX/CCSS correction path, and
    flicker/refresh-timing tuning across app sessions (#531, #535, #600) and
    push them to the bridge so they take effect immediately. If the bridge is
    unreachable the selection still saves — it applies next time the app
    reconnects and re-pushes it.
    """
    _prefs["argyll"] = {
        "port": body.port or "",
        "instrument_name": body.instrument_name or "",
        "correction_path": body.correction_path or "",
        "refresh_mode": body.refresh_mode or "",
        "refresh_rate_hz": body.refresh_rate_hz,
        "integration_mode": body.integration_mode or "",
    }
    _save_prefs()

    pushed = False
    url = _zro_bridge.get()
    if url:
        try:
            resp = httpx.post(
                f"{url}/config/argyll-port",
                json={
                    "port": body.port,
                    "correction_path": body.correction_path,
                    "refresh_mode": body.refresh_mode,
                    "refresh_rate_hz": body.refresh_rate_hz,
                    "integration_mode": body.integration_mode,
                },
                timeout=_ZRO_BRIDGE_TIMEOUT,
            )
            resp.raise_for_status()
            pushed = True
        except Exception:
            logger.warning("Could not push argyll port selection to bridge at %s", url, exc_info=True)

    return {"ok": True, "argyll": _prefs["argyll"], "pushed_to_bridge": pushed}


@app.get("/api/prefs")
def get_prefs():
    # Report the URL and Dogegen values in use, which may come from env vars
    # rather than saved prefs.
    return {
        **_prefs,
        "bridge_url": _zro_bridge.get(),
        "dogegen": dict(_dogegen_config),
        "dogegen_agent_url": _dogegen_agent.get(),
        "llm": _effective_llm(),
    }


@app.post("/api/prefs")
def save_prefs_endpoint(req: PrefsReq):
    # Validate every field before applying, so a rejected request does not
    # leave earlier fields changed in live state.
    if req.signal_range is not None and req.signal_range not in ("full", "limited"):
        raise HTTPException(400, "signal_range must be 'full' or 'limited'")
    if req.code_scale is not None and req.code_scale not in ("8bit", "10bit"):
        raise HTTPException(400, "code_scale must be '8bit' or '10bit'")
    if req.autocal_apply_mode is not None and req.autocal_apply_mode not in ("manual", "adb"):
        raise HTTPException(400, "autocal_apply_mode must be 'manual' or 'adb'")
    if req.autocal_damping is not None and not (0.0 < req.autocal_damping <= 1.0):
        raise HTTPException(400, "autocal_damping must be in (0, 1]")
    if req.autocal_max_iterations is not None and not (1 <= req.autocal_max_iterations <= 50):
        raise HTTPException(400, "autocal_max_iterations must be between 1 and 50")
    if req.autocal_bridge_timeout is not None and not (1.0 <= req.autocal_bridge_timeout <= 120.0):
        raise HTTPException(400, "autocal_bridge_timeout must be between 1 and 120 seconds")
    if req.autocal_bridge_poll_interval is not None and not (
        0.05 <= req.autocal_bridge_poll_interval <= 5.0
    ):
        raise HTTPException(400, "autocal_bridge_poll_interval must be between 0.05 and 5 seconds")

    sd = _prefs["session_defaults"]
    if req.signal_range is not None:
        sd["signal_range"] = req.signal_range
    if req.code_scale is not None:
        sd["code_scale"] = req.code_scale
    if req.pattern_generator is not None:
        sd["pattern_generator"] = req.pattern_generator
    if not isinstance(_prefs.get("llm"), dict):
        _prefs["llm"] = {"endpoint": "", "model": ""}
    if req.llm_endpoint is not None:
        _prefs["llm"]["endpoint"] = req.llm_endpoint.strip()
    if req.llm_model is not None:
        _prefs["llm"]["model"] = req.llm_model.strip()
    if req.watch_folder is not None:
        _prefs["watch_folder"] = req.watch_folder.strip()
    autocal_prefs = _prefs.setdefault("autocal", dict(_AUTOCAL_DEFAULTS))
    if req.autocal_apply_mode is not None:
        autocal_prefs["apply_mode"] = req.autocal_apply_mode
    if req.autocal_damping is not None:
        autocal_prefs["damping"] = req.autocal_damping
    if req.autocal_max_iterations is not None:
        autocal_prefs["max_iterations"] = req.autocal_max_iterations
    if req.autocal_skip_stalled_controls is not None:
        autocal_prefs["skip_stalled_controls"] = req.autocal_skip_stalled_controls
    if req.autocal_bridge_timeout is not None:
        autocal_prefs["bridge_timeout"] = req.autocal_bridge_timeout
    if req.autocal_bridge_poll_interval is not None:
        autocal_prefs["bridge_poll_interval"] = req.autocal_bridge_poll_interval
    _save_prefs()
    return {"ok": True, **get_prefs()}


def _trigger_bridge_measure(
    url: Optional[str] = None, read_timeout: float = 0.0
) -> Dict[str, Any]:
    target_url = url if (url is not None and url.strip()) else _zro_bridge.get()
    if not target_url:
        raise HTTPException(
            400,
            'ZRO Bridge URL not configured.  Set ZRO_BRIDGE_URL env var or POST /api/zro/bridge/config { "url": "http://<windows-pc>:7070" }',
        )
    # The argyll backend replies only after the meter read (up to 20 s by default).
    timeout = httpx.Timeout(
        max(_ZRO_PATCH_ALLOWANCE_S, read_timeout), connect=_ZRO_CONNECT_TIMEOUT_S
    )
    try:
        resp = httpx.post(f"{target_url}/measure", timeout=timeout)
        resp.raise_for_status()
        return resp.json()
    except httpx.ConnectTimeout:
        raise HTTPException(502, f"Cannot reach ZRO Bridge at {target_url}")
    except httpx.TimeoutException:
        raise HTTPException(504, "ZRO Bridge timed out while measuring; check the meter.")
    except httpx.ConnectError:
        raise HTTPException(
            502,
            f"Cannot reach ZRO Bridge at {target_url} — is start.bat running on the Windows PC?",
        )
    except httpx.HTTPStatusError as exc:
        raise HTTPException(502, f"ZRO Bridge error: {exc.response.text}")
    except Exception as exc:
        raise HTTPException(500, f"ZRO Bridge proxy error: {exc}")


def _has_reading(response: Any) -> bool:
    """True when the bridge answered with a reading (ArgyllCMS), not just a trigger."""
    return isinstance(response, dict) and (
        response.get("method") == "argyll" or any(k in response for k in ("X", "Y", "Z"))
    )


def _save_bridge_reading(
    sid: str, response: Dict[str, Any], *, step: str, colour: Optional[str] = None
) -> Any:
    """Validate and save a bridge reading; raises ``ValueError`` if not saved."""
    reading = _checked_reading(response)
    if not reading.get("ok") or not all(k in reading for k in ("X", "Y", "Z", "x", "y")):
        raise ValueError(reading.get("error") or "Meter returned an invalid reading")
    measurement = store.import_meter_reading(sid, reading, step=step, colour=colour)
    _fw_broadcast({"type": "session_updated"})  # refreshes /events/{sid} clients
    return measurement


@app.post("/api/zro/trigger")
@app.post("/api/bridge/measure")
def zro_trigger(body: ZroBridgeMeasureBody = Body(default_factory=dict)):
    """Trigger one measurement.

    With ``session_id``, a reading returned by the bridge is saved to that
    session and the reply carries ``saved`` plus ``session`` or ``reason``.
    """
    url_val = body.get("url") if isinstance(body, dict) else getattr(body, "url", None)
    sid = body.get("session_id") if isinstance(body, dict) else getattr(body, "session_id", None)
    step = store.get(sid).get("step") if sid else None
    response = _trigger_bridge_measure(url_val)
    if not _has_reading(response):
        return response
    # NaN/inf cannot be serialised into the reply, so bad values are stripped.
    reading = _checked_reading(response)
    if not sid:
        return reading
    try:
        measurement = _save_bridge_reading(sid, response, step=step)
    except ValueError as exc:
        return {**reading, "saved": False, "reason": str(exc)}
    session = store.get(sid)
    _maybe_trigger_llm(sid, session)
    return {
        **reading,
        "saved": True,
        "label": measurement.label,
        "session": _session_view(session),
    }


# ── Autocal: guided closed-loop measure → correct → apply → re-measure ───────


def _iteration_event_to_dict(event: Any) -> Dict[str, Any]:
    return {
        "colour": event.colour,
        "control": event.control,
        "iteration": event.iteration,
        "error": event.error,
        "delta_e": event.delta_e,
        "step": event.correction.step,
        "new_value": event.correction.new_value,
        "damping": event.correction.damping,
        "gain": event.correction.gain,
        "gain_source": event.correction.gain_source,
        "oscillating": event.correction.oscillating,
        "stalled": event.correction.stalled,
        "out_of_range": event.correction.out_of_range,
        "reason": event.correction.reason,
        "apply_ok": event.apply_result.ok,
        "apply_message": event.apply_result.message,
        "requires_user_action": event.apply_result.requires_user_action,
    }


def _autocal_get_confirm_event(sid: str) -> threading.Event:
    with _autocal_confirm_lock:
        ev = _autocal_confirm_events.get(sid)
        if ev is None:
            ev = threading.Event()
            _autocal_confirm_events[sid] = ev
        return ev


def _autocal_begin_wait(sid: str, ev: threading.Event) -> str:
    """Start a fresh pause: clear the event and mint a new wait id atomically."""
    with _autocal_confirm_lock:
        ev.clear()
        wait_id = uuid.uuid4().hex
        _autocal_wait_ids[sid] = wait_id
        return wait_id


def _autocal_end_wait(sid: str, wait_id: Optional[str]) -> None:
    """Clear the wait id only if it still belongs to this pause."""
    if not wait_id:
        return
    with _autocal_confirm_lock:
        if _autocal_wait_ids.get(sid) == wait_id:
            _autocal_wait_ids.pop(sid, None)


def _autocal_clear_wait(sid: str) -> None:
    with _autocal_confirm_lock:
        _autocal_wait_ids.pop(sid, None)


_ADB_CMS_KEY_BY_CANONICAL: Dict[str, str] = {
    "Hue": "hue",
    "Saturation": "sat",
    "Brightness": "bri",
}

_CMS_CONTROL_ALIASES: Dict[str, Tuple[str, ...]] = {
    "Hue": ("hue",),
    "Saturation": ("saturation", "sat"),
    "Brightness": ("brightness", "luminance", "bri", "lum"),
}


def _is_cms_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _seed_cms_values_from_adb(
    colours: List[str],
    controls: List[str],
    device: Optional[str],
    config: ControllerConfig,
) -> Tuple[Optional[Dict[str, Dict[str, int]]], Optional[str]]:
    """Read live CMS slider values from ADB and map hue/sat/bri to loop controls (#697)."""
    try:
        res = _adb.get_all_cms_values(device=device)
    except Exception as exc:
        return None, str(exc) or exc.__class__.__name__

    if not isinstance(res, dict) or not res.get("ok"):
        reason = (
            (res.get("stderr") or res.get("stdout") or "read-back failed").strip()
            if isinstance(res, dict)
            else "invalid ADB response"
        )
        return None, reason or "read-back failed"

    raw_values = res.get("values")
    if not isinstance(raw_values, dict):
        return None, "ADB response missing values"

    seeded: Dict[str, Dict[str, int]] = {}
    for colour in colours:
        raw_colour = raw_values.get(colour)
        if not isinstance(raw_colour, dict):
            return None, f"missing ADB CMS values for {colour}"
        colour_map: Dict[str, int] = {}
        for control in controls:
            canonical = CONTROL_CANONICAL_NAME.get(control, control)
            adb_key = _ADB_CMS_KEY_BY_CANONICAL.get(canonical)
            val = raw_colour.get(adb_key) if adb_key else None
            if not _is_cms_int(val) or not (config.control_min <= val <= config.control_max):
                return None, f"missing or invalid ADB CMS value for {colour} {control}"
            colour_map[control] = val
        seeded[colour] = colour_map
    return seeded, None


def _seed_cms_values_from_session(
    session: Dict[str, Any],
    colours: List[str],
    controls: List[str],
    config: ControllerConfig,
) -> Tuple[Dict[str, Dict[str, int]], List[Tuple[str, str]]]:
    """Seed manual-mode CMS values from session tv_settings.cms_sliders (#697).

    Returns ``(initial_values, assumed_zero)`` where ``assumed_zero`` lists each
    ``(colour, canonical_control)`` pair that had no stored integer value and
    therefore defaulted to 0 so manual instructions stay relative and state the
    reset assumption explicitly. Raises HTTP 400 if any saved integer value is
    outside ``[config.control_min, config.control_max]``.
    """
    tv_settings = session.get("tv_settings")
    raw_sliders = tv_settings.get("cms_sliders") if isinstance(tv_settings, dict) else None
    if not isinstance(raw_sliders, dict):
        raw_sliders = {}
    lower_sliders = {k.lower(): v for k, v in raw_sliders.items() if isinstance(k, str)}

    seeded: Dict[str, Dict[str, int]] = {}
    assumed_zero: List[Tuple[str, str]] = []
    for colour in colours:
        colour_entry = raw_sliders.get(colour)
        if colour_entry is None:
            colour_entry = lower_sliders.get(colour.lower())
        lower_entry = (
            {k.lower(): v for k, v in colour_entry.items() if isinstance(k, str)}
            if isinstance(colour_entry, dict)
            else {}
        )
        colour_map: Dict[str, int] = {}
        for control in controls:
            canonical = CONTROL_CANONICAL_NAME.get(control, control)
            aliases = (control.lower(),) + _CMS_CONTROL_ALIASES.get(canonical, ())
            found: Optional[int] = None
            for key in aliases:
                candidate = lower_entry.get(key)
                if _is_cms_int(candidate):
                    found = candidate
                    break
            if found is None:
                for key in aliases:
                    candidate = lower_sliders.get(f"{colour.lower()}_{key}")
                    if _is_cms_int(candidate):
                        found = candidate
                        break
            if found is not None:
                if not (config.control_min <= found <= config.control_max):
                    raise HTTPException(
                        400,
                        f"Saved CMS value for {colour} {control} ({found}) is outside "
                        f"supported range [{config.control_min}, {config.control_max}].",
                    )
                colour_map[control] = found
            else:
                colour_map[control] = 0
                assumed_zero.append((colour, canonical))
        seeded[colour] = colour_map
    return seeded, assumed_zero


def _cms_control_aliases(control: str) -> set[str]:
    canonical = CONTROL_CANONICAL_NAME.get(control, control)
    return {control.lower(), *_CMS_CONTROL_ALIASES.get(canonical, ())}


def _strip_cms_slider_control(
    cms_sliders: Dict[str, Any], colour: str, control: str
) -> bool:
    """Remove all nested and flat alias entries for (colour, control) from cms_sliders."""
    changed = False
    aliases = _cms_control_aliases(control)
    colour_lower = colour.lower()
    flat_targets = {f"{colour_lower}_{alias}" for alias in aliases}

    for key in list(cms_sliders.keys()):
        if not isinstance(key, str):
            continue
        key_lower = key.lower()
        if key_lower in flat_targets:
            del cms_sliders[key]
            changed = True
        elif key_lower == colour_lower and isinstance(cms_sliders[key], dict):
            nested = cms_sliders[key]
            for ctrl_key in list(nested.keys()):
                if isinstance(ctrl_key, str) and ctrl_key.lower() in aliases:
                    del nested[ctrl_key]
                    changed = True
            if not nested:
                del cms_sliders[key]
    return changed


def _update_session_cms_sliders(
    sid: str,
    *,
    confirmed: Optional[Dict[Tuple[str, str], int]] = None,
    unknown: Iterable[Tuple[str, str]] = (),
) -> None:
    """Persist user-confirmed manual CMS values and clear unconfirmed ones (#697)."""
    confirmed = confirmed or {}
    unknown_list = list(unknown)
    if not confirmed and not unknown_list:
        return

    with store._lock:
        session = store.sessions.get(sid)
        if session is None:
            return
        tv_settings = session.get("tv_settings")
        if not isinstance(tv_settings, dict):
            if not confirmed:
                return
            tv_settings = {}
            session["tv_settings"] = tv_settings
        cms_sliders = tv_settings.get("cms_sliders")
        if not isinstance(cms_sliders, dict):
            if not confirmed:
                return
            cms_sliders = {}
            tv_settings["cms_sliders"] = cms_sliders

        changed = False
        for (colour, control), value in confirmed.items():
            existing_colour_keys = [
                k
                for k, v in cms_sliders.items()
                if isinstance(k, str) and k.lower() == colour.lower() and isinstance(v, dict)
            ]
            if colour in existing_colour_keys:
                target_colour_key = colour
            elif existing_colour_keys:
                target_colour_key = existing_colour_keys[0]
            else:
                target_colour_key = colour

            _strip_cms_slider_control(cms_sliders, colour, control)
            colour_dict = cms_sliders.get(target_colour_key)
            if not isinstance(colour_dict, dict):
                colour_dict = {}
                cms_sliders[target_colour_key] = colour_dict
            colour_dict[control] = value
            changed = True

        for colour, control in unknown_list:
            if _strip_cms_slider_control(cms_sliders, colour, control):
                changed = True

        if changed:
            _save_session(sid)


def _is_assumed_zero_control(
    apply_target: ApplyTarget, colour: str, canonical_control: str
) -> bool:
    """Return True when apply_target treats (colour, canonical_control) as assumed-zero."""
    target = apply_target.fallback if isinstance(apply_target, FallbackApplyTarget) else apply_target
    return isinstance(target, ManualApplyTarget) and target.is_assumed_zero(
        colour, canonical_control
    )


def _run_autocal_background(
    sid: str,
    starting: StartingAutocalLoop,
    loop: AutocalLoop,
    colours: List[str],
    patch_for_colour: Any,
) -> None:
    # #641: swap the StartingAutocalLoop placeholder for the real loop and
    # inherit a cancel() that arrived during the startup window.
    with _autocal_loops_lock:
        if _autocal_loops.get(sid) is starting:
            _autocal_loops[sid] = loop
            logger.debug("Autocal worker for %s swapped placeholder for real loop", sid)
    if starting.cancelled:
        loop.cancel()

    is_manual = isinstance(loop.apply_target, ManualApplyTarget)
    # Pending actionable user-confirmable instructions (manual mode or
    # ADB-to-manual fallback) in the current iteration: maps
    # (colour, profile_control) -> new_value when the starting value was known.
    # Controls are marked unknown in the session as soon as the instruction is
    # emitted, and written back only on confirm (#697).
    pending_manual: Dict[Tuple[str, str], int] = {}

    confirm_event = _autocal_get_confirm_event(sid)
    with _autocal_confirm_lock:
        confirm_event.clear()
        _autocal_wait_ids.pop(sid, None)
    current_wait_id: Optional[str] = None

    def on_iteration(event: Any) -> None:
        if event.apply_result.ok:
            if event.apply_result.requires_user_action:
                # Mark unknown before broadcasting so a crash, restart, or stop
                # during the pause cannot reuse the old saved value (#697).
                _update_session_cms_sliders(sid, unknown=[(event.colour, event.control)])
                if not _is_assumed_zero_control(
                    loop.apply_target, event.colour, event.correction.control
                ):
                    pending_manual[(event.colour, event.control)] = event.correction.new_value
            elif not is_manual:
                # ADB auto-apply succeeded and passed read-back verification (or
                # confirmed no change needed against live TV read-back): persist
                # the live value immediately (#697).
                _update_session_cms_sliders(
                    sid, confirmed={(event.colour, event.control): event.correction.new_value}
                )
        _autocal_broadcast(sid, {"event": "autocal_iteration", "data": _iteration_event_to_dict(event)})

    def on_waiting(colour: str, iteration: int) -> None:
        nonlocal current_wait_id
        # Clear any early /autocal/confirm that arrived before this pause so it
        # cannot auto-advance and save an unapplied value (#697).
        current_wait_id = _autocal_begin_wait(sid, confirm_event)
        _autocal_broadcast(sid, {"event": "autocal_waiting", "data": {"colour": colour, "iteration": iteration, "wait_id": current_wait_id}})

    def confirm_step() -> bool:
        # Poll rather than wait indefinitely so a stop request (which only
        # sets loop.cancel(), not this event) is noticed within ~1s.
        confirmed = False
        try:
            while not loop.cancelled:
                if confirm_event.wait(timeout=1.0):
                    confirmed = True
                    break
        finally:
            _autocal_end_wait(sid, current_wait_id)
        if pending_manual:
            if confirmed:
                _update_session_cms_sliders(sid, confirmed=dict(pending_manual))
            pending_manual.clear()
        return confirmed

    def wait_for_patch(colour: str, message: str) -> bool:
        wait_id = _autocal_begin_wait(sid, confirm_event)
        on_waiting_data = {"colour": colour, "iteration": 0, "message": message, "wait_id": wait_id}
        _autocal_broadcast(sid, {"event": "autocal_waiting", "data": on_waiting_data})
        def on_tuner() -> bool:
            return (_sessions.get(sid) or {}).get("step") == "color_tuner"

        # Leaving Color Tuner unmounts the prompt, so end the run.
        try:
            while not loop.cancelled and on_tuner():
                if confirm_event.wait(timeout=1.0):
                    return not loop.cancelled and on_tuner()
            return False
        finally:
            _autocal_end_wait(sid, wait_id)

    loop.measurement_source.cancelled = lambda: loop.cancelled
    loop.measurement_source.wait_for_patch = wait_for_patch
    loop.on_iteration = on_iteration
    loop.on_waiting = on_waiting
    loop.confirm_step = confirm_step
    _autocal_broadcast(sid, {"event": "autocal_start", "data": {"colours": colours}})
    try:
        result = loop.run(colours, patch_for_colour)
        history_payload: Dict[str, Any] = {"colours": {}, "cancelled": result.cancelled}
        for colour, cr in result.colours.items():
            history_payload["colours"][colour] = {
                "converged": cr.converged,
                "reason": cr.stopped_reason,
                "delta_e": cr.delta_e,
                "iterations": cr.iterations,
                "history": [_iteration_event_to_dict(e) for e in cr.history],
            }
            _autocal_broadcast(
                sid,
                {
                    "event": "autocal_colour_done",
                    "data": {
                        "colour": colour,
                        "converged": cr.converged,
                        "reason": cr.stopped_reason,
                        "delta_e": cr.delta_e,
                        "iterations": cr.iterations,
                    },
                },
            )
        with _autocal_history_lock:
            _autocal_last_run[sid] = history_payload
        _autocal_broadcast(sid, {"event": "autocal_done", "data": {"cancelled": result.cancelled}})
    except Exception as exc:
        logger.error("Autocal run failed  sid=%s error=%s", sid, exc, exc_info=True)
        with _autocal_history_lock:
            _autocal_last_run[sid] = {
                "colours": {},
                "cancelled": loop.cancelled,
                "error": str(exc),
            }
        _autocal_broadcast(sid, {"event": "autocal_error", "data": str(exc)})
    finally:
        with _autocal_loops_lock:
            _autocal_loops.pop(sid, None)
        with _autocal_confirm_lock:
            _autocal_confirm_events.pop(sid, None)
            _autocal_wait_ids.pop(sid, None)


class StartingAutocalLoop:
    """Placeholder registered while autocal is starting up (#641).

    Implements the tiny ``cancel()``/``cancelled`` surface of
    ``AutocalLoop`` so the stop endpoint can already cancel a run during the
    startup window (before the real loop object is swapped in). The real loop
    inherits the cancel signal when the background worker starts.
    """

    def __init__(self) -> None:
        self._cancel = threading.Event()

    def cancel(self) -> None:
        self._cancel.set()

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()


@app.post("/api/session/{sid}/autocal/run")
def autocal_run(sid: str, req: AutocalRunReq):
    session = store.get(sid)
    target = session.get("target")
    if not target:
        raise HTTPException(400, "Session has no calibration target set.")
    tv_key = session.get("tv_key", "")
    tv = _get_tv_profile(tv_key) if tv_key else None
    if not tv:
        raise HTTPException(400, "No TV profile selected for this session.")

    # --- #641: atomic check-and-reserve ------------------------------------
    # Two concurrent POST .../autocal/run previously both passed the check,
    # then the second overwrote the first's dict entry and orphaned its
    # first-running loop (whose `finally` would also pop the second run's
    # entry). Fix: reserve the slot by registering a `StartingAutocalLoop`
    # placeholder under the SAME lock acquisition as the check, then validate
    # / construct the loop. The worker thread swaps in the real loop on
    # startup (inheriting a cancel that arrived in that window via
    # starting.cancelled); if validation or construction raises before the
    # thread starts, the placeholder is popped.
    thread_started = False
    with _autocal_loops_lock:
        if sid in _autocal_loops:
            raise HTTPException(409, "Autocal is already running for this session.")
        starting = StartingAutocalLoop()
        _autocal_loops[sid] = starting
        logger.debug("Reserved autocal slot for session %s", sid)

    try:
        colours = req.colours or list(tv.CMS_COLOURS)
        unknown = [c for c in colours if c not in tv.CMS_COLOURS]
        if unknown:
            raise HTTPException(400, f"Unknown CMS colours for {tv_key}: {unknown}")

        autocal_prefs = _prefs.get("autocal", _AUTOCAL_DEFAULTS)
        apply_mode = req.apply_mode or autocal_prefs.get("apply_mode", "manual")
        if apply_mode not in ("manual", "adb"):
            raise HTTPException(400, "apply_mode must be 'manual' or 'adb'.")
        damping = req.damping if req.damping is not None else autocal_prefs.get("damping", ControllerConfig().damping)
        if not (0.0 < damping <= 1.0):
            raise HTTPException(400, "damping must be in (0, 1].")
        max_iterations = (
            req.max_iterations
            if req.max_iterations is not None
            else autocal_prefs.get("max_iterations", 8)
        )
        if not (1 <= max_iterations <= 50):
            raise HTTPException(400, "max_iterations must be between 1 and 50.")
        skip_stalled_controls = (
            req.skip_stalled_controls
            if req.skip_stalled_controls is not None
            else autocal_prefs.get("skip_stalled_controls", False)
        )
        bridge_timeout = (
            req.bridge_timeout
            if req.bridge_timeout is not None
            else autocal_prefs.get("bridge_timeout", _AUTOCAL_BRIDGE_TIMEOUT)
        )
        if not (1.0 <= bridge_timeout <= 120.0):
            raise HTTPException(400, "bridge_timeout must be between 1 and 120 seconds.")
        bridge_poll_interval = (
            req.bridge_poll_interval
            if req.bridge_poll_interval is not None
            else autocal_prefs.get("bridge_poll_interval", _AUTOCAL_POLL_INTERVAL)
        )
        if not (0.05 <= bridge_poll_interval <= 5.0):
            raise HTTPException(400, "bridge_poll_interval must be between 0.05 and 5 seconds.")

        config = ControllerConfig(damping=damping)
        admitted_controls = admit_cms_controls(list(tv.CMS_CONTROLS), config)

        adb_fallback_reason: Optional[str] = None
        if apply_mode == "adb":
            seeded_adb, adb_err = _seed_cms_values_from_adb(
                colours, admitted_controls, req.device, config
            )
            if seeded_adb is not None:
                initial_values = seeded_adb
                # ADB auto-apply falls back to a manual instruction (and the loop
                # pauses for user confirmation) on any ADB failure — roadmap Item 1f.
                apply_target: ApplyTarget = FallbackApplyTarget(
                    AdbApplyTarget(device=req.device), ManualApplyTarget()
                )
            else:
                logger.warning(
                    "Autocal ADB CMS read-back failed for session %s (%s); falling back to manual",
                    sid,
                    adb_err,
                )
                apply_mode = "manual"
                adb_fallback_reason = (
                    f"ADB CMS read-back failed ({adb_err}); falling back to manual"
                )

        if apply_mode == "manual":
            initial_values, assumed_zero = _seed_cms_values_from_session(
                session, colours, admitted_controls, config
            )
            apply_target = ManualApplyTarget(
                assumed_zero=assumed_zero,
                fallback_notice=adb_fallback_reason,
            )

        measurement_source = _SessionCmsMeasurementSource(
            sid, timeout=bridge_timeout, poll_interval=bridge_poll_interval
        )
        loop = AutocalLoop(
            measurement_source,
            apply_target,
            _scoring_target(session, target),
            list(tv.CMS_CONTROLS),
            signal_range=session.get("signal_range", "auto"),
            code_scale=session.get("code_scale", "8bit"),
            config=config,
            max_iterations=max_iterations,
            skip_stalled_controls=skip_stalled_controls,
            initial_values=initial_values,
        )

        # Keep the StartingAutocalLoop placeholder in the dict until the
        # worker thread swaps it (#641): that way a stop() arriving before
        # the worker starts still lands on a cancellable object, and the
        # placeholder inherits the cancel via starting.cancelled.
        signal_range = session.get("signal_range", "auto")
        code_scale = session.get("code_scale", "8bit")
        patch_rgb = _cms_patches(signal_range, code_scale)

        def patch_for_colour(colour: str) -> Patch:
            rgb = patch_rgb.get(colour, (235, 235, 235))
            return Patch(
                label=colour, r_target=rgb[0], g_target=rgb[1], b_target=rgb[2], meas_xyz=(0, 0, 0), kind="color"
            )

        # Clear any prior run's history before starting the new run so a
        # fast-converging loop doesn't race against the clear (#641).
        with _autocal_history_lock:
            _autocal_last_run.pop(sid, None)

        t = threading.Thread(
            target=_run_autocal_background,
            args=(sid, starting, loop, colours, patch_for_colour),
            daemon=True,
        )
        t.start()
        thread_started = True
        response: Dict[str, Any] = {
            "status": "running",
            "colours": colours,
            "apply_mode": apply_mode,
            "damping": damping,
            "max_iterations": max_iterations,
            "skip_stalled_controls": skip_stalled_controls,
            "bridge_timeout": bridge_timeout,
            "bridge_poll_interval": bridge_poll_interval,
        }
        if adb_fallback_reason is not None:
            response["fallback_reason"] = adb_fallback_reason
        return response
    finally:
        # If we raised before the worker thread started (validation or
        # construction failure), release the reserved placeholder so the
        # slot doesn't wedge future autocal runs (#641).
        if not thread_started:
            with _autocal_loops_lock:
                if _autocal_loops.get(sid) is starting:
                    _autocal_loops.pop(sid, None)
                    logger.warning(
                        "Released unstarted autocal placeholder for %s "
                        "(validation or construction failed)", sid
                    )


@app.post("/api/session/{sid}/autocal/stop")
def autocal_stop(sid: str):
    store.get(sid)  # raises 404 if session doesn't exist
    with _autocal_loops_lock:
        loop = _autocal_loops.get(sid)
    if loop is None:
        return {"status": "not_running"}
    loop.cancel()
    _autocal_clear_wait(sid)
    # StartingAutocalLoop placeholder: .cancel() sets its event, the worker
    # thread reads it on startup via starting.cancelled and cancels the real
    # loop before running (#641).
    return {"status": "stopping"}


@app.post("/api/session/{sid}/autocal/confirm")
def autocal_confirm(sid: str, req: Optional[AutocalConfirmReq] = None):
    """Unblocks a running autocal loop that's paused waiting for the user to
    apply a manual (or ADB-fallback) instruction on the TV — call this after
    making the change, in lieu of a physical "Remeasure" button."""
    store.get(sid)  # raises 404 if session doesn't exist
    with _autocal_loops_lock:
        loop = _autocal_loops.get(sid)
    if not loop:
        return {"status": "not_running"}
    wait_id = req.wait_id if req is not None else None
    # Validate and release atomically under the same lock that begins and
    # ends pauses, so a pause cannot change between check and ev.set().
    with _autocal_confirm_lock:
        ev = _autocal_confirm_events.get(sid)
        if ev is None or not wait_id or _autocal_wait_ids.get(sid) != wait_id:
            return {"status": "not_waiting"}
        _autocal_wait_ids.pop(sid, None)
        ev.set()
    return {"status": "confirmed"}


@app.get("/api/session/{sid}/autocal/history")
def autocal_history(sid: str):
    store.get(sid)  # raises 404 if session doesn't exist
    with _autocal_history_lock:
        recorded = _autocal_last_run.get(sid)
    with _autocal_loops_lock:
        running = sid in _autocal_loops
    if recorded is None:
        return {"available": False, "running": running}
    return {"available": True, "running": running, **recorded}


@app.get("/api/session/{sid}/autocal/stream")
async def autocal_stream(sid: str):
    store.get(sid)  # raises 404 if session doesn't exist
    ev_queue = _autocal_subscribe(sid)

    async def _generator():
        try:
            while True:
                try:
                    payload = await asyncio.to_thread(ev_queue.get, timeout=20.0)
                    event_type = payload.get("event", "autocal_iteration")
                    data = json.dumps(payload.get("data", {}))
                    yield f"event: {event_type}\ndata: {data}\n\n"
                except queue.Empty:
                    yield ": keep-alive\n\n"
        finally:
            _autocal_unsubscribe(sid, ev_queue)

    return StreamingResponse(
        _generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/session/{sid}/watch")
def session_watch_start(sid: str, body: WatchStartBody):
    return watch_config(WatchConfigBody(sid=sid, path=body.path))


@app.post("/api/watch/stop")
def watch_stop():
    return watch_config_delete()


_WATCH_ROOT = Path(os.getenv("WATCH_ROOT", Path.home().resolve())).resolve()


@app.post("/api/watch/config")
def watch_config(body: WatchConfigBody):
    sid = body.sid
    session = store.get(sid)
    abs_path = Path(body.path).resolve()
    try:
        abs_path.relative_to(_WATCH_ROOT)
    except ValueError:
        raise HTTPException(400, "Watch path must be within allowed directory")
    csv_parent_exists = str(abs_path).lower().endswith(".csv") and os.path.isdir(
        os.path.dirname(str(abs_path)) or "."
    )
    if not (os.path.isdir(str(abs_path)) or csv_parent_exists):
        raise HTTPException(400, f"Watch path does not exist: {body.path!r}")
    try:
        _fw_start(
            body.path,
            lambda: _sessions.get(sid),
            lambda: _save_session(sid),
            measurement_deserializer=_deserialize_measurement,
            grayscale_level_count=len(
                _grayscale_levels_for_ramp(session.get("grayscale_ramp_steps", 11))
            ),
            post_import_hook=lambda sess: _maybe_trigger_llm(sid, sess),
            session_lock=store._lock,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    _watched_session.set(sid)
    return _watch_status_payload()


@app.delete("/api/watch/config")
def watch_config_delete():
    _fw_stop()
    _watched_session.set(None)
    return _watch_status_payload()


@app.get("/api/watch/status")
def watch_status():
    return _watch_status_payload()


@app.get("/api/watch/events")
async def watch_events():
    ev_queue = _fw_subscribe()

    async def _generator():
        try:
            while True:
                try:
                    payload = await asyncio.to_thread(ev_queue.get, timeout=20.0)
                    yield f"data: {json.dumps(payload)}\n\n"
                except queue.Empty:
                    yield ": keep-alive\n\n"
        finally:
            _fw_unsubscribe(ev_queue)

    return StreamingResponse(
        _generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


_SESSION_EVENTS_POLL_INTERVAL = 5.0


@app.get("/events/{sid}")
async def session_events(sid: str):
    store.get(sid)
    ev_queue = _fw_subscribe()

    async def _generator():
        try:
            session = _sessions.get(sid)
            if session:
                yield f"event: session\ndata: {json.dumps(_session_view(session))}\n\n"
            last_watch_status = json.dumps(_watch_status_payload())
            yield f"event: watch_status\ndata: {last_watch_status}\n\n"
            while True:
                try:
                    await asyncio.to_thread(
                        ev_queue.get, timeout=_SESSION_EVENTS_POLL_INTERVAL
                    )
                    session = _sessions.get(sid)
                    if session:
                        yield f"event: session\ndata: {json.dumps(_session_view(session))}\n\n"
                    last_watch_status = json.dumps(_watch_status_payload())
                    yield f"event: watch_status\ndata: {last_watch_status}\n\n"
                except queue.Empty:
                    current_watch_status = json.dumps(_watch_status_payload())
                    if current_watch_status != last_watch_status:
                        last_watch_status = current_watch_status
                        yield f"event: watch_status\ndata: {last_watch_status}\n\n"
                    else:
                        yield ": keep-alive\n\n"
        finally:
            _fw_unsubscribe(ev_queue)

    return StreamingResponse(
        _generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/api/logs/stream")
async def logs_stream():
    q = _log_buffer.subscribe()

    async def _generator():
        try:
            # Send the recent buffer first so the panel populates immediately
            for line in _log_buffer.snapshot():
                yield f"data: {json.dumps(line)}\n\n"
            while True:
                try:
                    line = await asyncio.to_thread(q.get, timeout=20.0)
                    yield f"data: {json.dumps(line)}\n\n"
                except queue.Empty:
                    yield ": keep-alive\n\n"
        finally:
            _log_buffer.unsubscribe(q)

    return StreamingResponse(
        _generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


_static = Path(__file__).parent / "static"
_static.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory=str(_static)), name="static")

_assets = _static / "assets"
if _assets.exists():
    app.mount("/assets", StaticFiles(directory=str(_assets)), name="assets")


@app.get("/")
def root():
    return FileResponse(str(_static / "index.html"))


@app.get("/favicon.svg", include_in_schema=False)
def favicon():
    return FileResponse(str(_static / "favicon.svg"))


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("server:app", host="127.0.0.1", port=8000)
