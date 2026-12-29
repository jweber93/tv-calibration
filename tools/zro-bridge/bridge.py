#!/usr/bin/env python3
"""
ZRO Bridge — Windows companion service for the ZRO Calibration Helper.

Runs on the Windows PC alongside ColourSpace ZRO.  Exposes a small HTTP
server so that the Calibration Helper web app can trigger ZRO to take a
probe measurement without the user having to click anything.

Usage:
    python bridge.py               # reads bridge.json from same directory
    python bridge.py --config path\to\bridge.json
    python bridge.py --help

Endpoints:
    GET  /status   — health check; reports whether ZRO window is detected
    POST /measure  — trigger one probe measurement in ZRO

Configure bridge.json (see bridge.example.json) before starting.
"""

import argparse
import json
import logging
from pathlib import Path
from typing import Optional

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)

# ── Config ─────────────────────────────────────────────────────────────────────

DEFAULT_CONFIG = {
    "host": "0.0.0.0",
    "port": 7070,
    # "pyautogui" uses window-focus + keypress/click (no credentials needed).
    # "remote_control" uses the Light Illusion Integration Protocol over TCP
    # (requires the protocol document from Light Illusion Customer Downloads).
    # "argyll" reads the meter directly via ArgyllCMS's spotread — no ZRO or
    # ColourSpace license required at all.
    "backend": "pyautogui",

    # ── pyautogui backend settings ──────────────────────────────────────────
    # Partial window title to match (case-insensitive).
    "zro_window_title": "ColourSpace",
    # How to trigger a measurement:
    #   "key"   — bring ZRO to foreground, press the configured key.
    #   "click" — bring ZRO to foreground, click at measure_coords [x, y].
    "measure_action": "key",
    # Key to press when measure_action == "key".
    # Check your ZRO manual/settings for the correct shortcut.
    # Common values: "space", "return", "f5"
    "measure_key": "space",
    # Screen coordinates [x, y] to click when measure_action == "click".
    # Use a tool like WinSpy or inspect ZRO's Measure button position.
    "measure_coords": None,
    # Milliseconds to wait after bringing ZRO to foreground before triggering.
    "pre_trigger_delay_ms": 250,

    # ── remote_control backend settings ────────────────────────────────────
    # Host/port where ColourSpace's Remote Control server is listening.
    # Enable in ZRO: Graph Options → Remote Control → Servant → Local (port 20102).
    "remote_control_host": "127.0.0.1",
    "remote_control_port": 20102,

    # ── argyll backend settings ─────────────────────────────────────────────
    # Path to the spotread executable. Leave as "spotread" to resolve via
    # PATH, or set a full path if ArgyllCMS isn't on PATH.
    "argyll_spotread_path": "spotread",
    # Serial/USB port spotread should use, e.g. "COM3" or "/dev/ttyUSB0".
    # Leave null to let spotread auto-detect (most USB meters).
    "argyll_port": None,
    # Seconds to wait for a reading before giving up.
    "argyll_timeout_s": 20.0,
    # Path to a CCMX/CCSS meter correction file for spotread -X.
    # Colorimeters (i1Display, etc.) need one on wide-gamut panels for
    # accuracy; spectrophotometers (i1Pro) do not. Leave null to skip -X.
    "argyll_correction": None,
    # Refresh-timing tuning for flicker-prone panels (PWM-dimmed backlights,
    # some VA/edge-lit LCDs) — all optional, unset reproduces today's
    # `-e -O` command exactly. See README's ArgyllCMS section.
    # "refresh" (-Y r) or "non_refresh" (-Y n); leave null to use the
    # instrument's own display-type default.
    "argyll_refresh_mode": None,
    # Override spotread's auto-measured refresh rate (Hz), e.g. the panel's
    # PWM dimming frequency, via -Y R:<rate>. Leave null to auto-detect.
    "argyll_refresh_rate_hz": None,
    # "non_adaptive" (-Y A, fixed integration time) or "averaging" (-Y a,
    # instrument averaging mode where supported). Leave null for spotread's
    # adaptive default.
    "argyll_integration_mode": None,
}

_config: dict = dict(DEFAULT_CONFIG)


def load_config(path: Optional[Path] = None) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if path and path.exists():
        try:
            with open(path) as f:
                overrides = json.load(f)
            cfg.update(overrides)
            logger.info("Loaded config from %s", path)
        except Exception as exc:
            logger.warning("Could not load config %s: %s — using defaults", path, exc)
    else:
        logger.info("No config file found — using defaults (see bridge.example.json)")
    return cfg


# ── FastAPI app ─────────────────────────────────────────────────────────────────

app = FastAPI(title="ZRO Bridge", version="1.0")


@app.middleware("http")
async def reject_cross_origin(request: Request, call_next):
    """The backend calls this bridge server-to-server and sends no Origin."""
    if request.headers.get("origin"):
        return JSONResponse(
            status_code=403, content={"detail": "Cross-origin requests are not allowed"}
        )
    return await call_next(request)


@app.get("/status")
async def status():
    """Health check — reports whether ZRO window is currently detectable."""
    backend = _config.get("backend", "pyautogui")
    if backend == "pyautogui":
        from backends.pyautogui_backend import find_zro_window
        win = await run_in_threadpool(find_zro_window, _config["zro_window_title"])
        return {
            "ok": True,
            "backend": backend,
            "zro_window_found": win is not None,
            "zro_window_title": win.title if win else None,
        }
    elif backend == "remote_control":
        from backends.remote_control_backend import check_connection
        connected = await run_in_threadpool(
            check_connection,
            _config["remote_control_host"],
            _config["remote_control_port"],
        )
        return {
            "ok": True,
            "backend": backend,
            "remote_control_connected": connected,
            "remote_control_host": _config["remote_control_host"],
            "remote_control_port": _config["remote_control_port"],
        }
    elif backend == "argyll":
        from backends.argyll_backend import find_spotread
        resolved = await run_in_threadpool(find_spotread, _config["argyll_spotread_path"])
        return {
            "ok": True,
            "backend": backend,
            "spotread_found": resolved is not None,
            "spotread_path": resolved,
        }
    else:
        raise HTTPException(400, f"Unknown backend: {backend!r}")


@app.get("/instruments")
async def list_instruments():
    """
    Enumerate the meters ArgyllCMS's spotread currently detects (backend=argyll only).

    Returns {"ok": True, "instruments": [{"index": int, "name": str}, ...],
             "selected_port": <current argyll_port, or null>,
             "correction_path": <current argyll_correction, or null>,
             "refresh_mode": <current argyll_refresh_mode, or null>,
             "refresh_rate_hz": <current argyll_refresh_rate_hz, or null>,
             "integration_mode": <current argyll_integration_mode, or null>}.
    An empty instruments list means spotread ran but nothing is connected —
    that's a valid result, not an error.

    These reflect whichever values are currently in effect for reads:
    bridge.json's static ``argyll_*`` settings until/unless a client has
    since called ``POST /config/argyll-port``, which overrides them in
    memory for the rest of this bridge process's life.
    """
    backend = _config.get("backend", "pyautogui")
    if backend != "argyll":
        raise HTTPException(400, "Instrument discovery is only available for backend='argyll'.")

    from backends.argyll_backend import list_instruments_async
    result = await list_instruments_async(
        spotread_path=_config.get("argyll_spotread_path", "spotread"),
        timeout=_config.get("argyll_timeout_s", 20.0),
    )
    if not result["ok"]:
        raise HTTPException(502, result.get("error", "Instrument discovery failed"))
    return {
        **result,
        "selected_port": _config.get("argyll_port"),
        "correction_path": _config.get("argyll_correction"),
        "refresh_mode": _config.get("argyll_refresh_mode"),
        "refresh_rate_hz": _config.get("argyll_refresh_rate_hz"),
        "integration_mode": _config.get("argyll_integration_mode"),
    }


@app.post("/config/argyll-port")
def set_argyll_port(body: dict):
    """
    Select which detected instrument/port argyll reads use, and optionally
    its CCMX/CCSS correction file path and refresh-timing tuning, for the
    rest of this bridge process's lifetime (in-memory only — edit the
    corresponding argyll_* keys in bridge.json if you want the choice to
    survive a bridge restart too).

    Body: {"port": <str|null>, "correction_path"?: <str|null>,
           "refresh_mode"?: "refresh"|"non_refresh"|null,
           "refresh_rate_hz"?: <number|null>,
           "integration_mode"?: "non_adaptive"|"averaging"|null}.
    All keys besides ``port`` are optional — omit a key to leave it unchanged.
    """
    port = body.get("port") or None
    _config["argyll_port"] = port
    logger.info("Argyll port set to %r (runtime only)", port)
    response = {"ok": True, "argyll_port": port}
    if "correction_path" in body:
        correction_path = body.get("correction_path") or None
        _config["argyll_correction"] = correction_path
        logger.info("Argyll correction path set to %r (runtime only)", correction_path)
        response["argyll_correction"] = correction_path
    if "refresh_mode" in body:
        refresh_mode = body.get("refresh_mode") or None
        if refresh_mode not in (None, "refresh", "non_refresh"):
            raise HTTPException(400, "refresh_mode must be 'refresh', 'non_refresh', or null.")
        _config["argyll_refresh_mode"] = refresh_mode
        logger.info("Argyll refresh mode set to %r (runtime only)", refresh_mode)
        response["refresh_mode"] = refresh_mode
    if "refresh_rate_hz" in body:
        refresh_rate_hz = body.get("refresh_rate_hz") or None
        _config["argyll_refresh_rate_hz"] = refresh_rate_hz
        logger.info("Argyll refresh rate set to %r (runtime only)", refresh_rate_hz)
        response["refresh_rate_hz"] = refresh_rate_hz
    if "integration_mode" in body:
        integration_mode = body.get("integration_mode") or None
        if integration_mode not in (None, "non_adaptive", "averaging"):
            raise HTTPException(400, "integration_mode must be 'non_adaptive', 'averaging', or null.")
        _config["argyll_integration_mode"] = integration_mode
        logger.info("Argyll integration mode set to %r (runtime only)", integration_mode)
        response["integration_mode"] = integration_mode
    return response


@app.post("/measure")
async def trigger_measure():
    """
    Trigger one probe measurement.

    For "pyautogui"/"remote_control" this dispatches the trigger and returns
    immediately — the web app then waits for the ZRO file-watcher SSE event
    to confirm the CSV was written. "argyll" reads the meter directly and
    returns XYZ synchronously (no ZRO/file-watcher involved).
    """
    backend = _config.get("backend", "pyautogui")
    logger.info("Measurement trigger requested (backend=%s)", backend)

    if backend == "pyautogui":
        from backends.pyautogui_backend import trigger_measurement
        result = await run_in_threadpool(
            trigger_measurement,
            window_title=_config["zro_window_title"],
            action=_config["measure_action"],
            key=_config.get("measure_key", "space"),
            coords=_config.get("measure_coords"),
            pre_delay_ms=_config.get("pre_trigger_delay_ms", 250),
        )
        if not result["ok"]:
            raise HTTPException(502, result.get("error", "Trigger failed"))
        return result

    elif backend == "remote_control":
        from backends.remote_control_backend import trigger_measurement
        result = await run_in_threadpool(
            trigger_measurement,
            host=_config["remote_control_host"],
            port=_config["remote_control_port"],
        )
        if not result["ok"]:
            raise HTTPException(502, result.get("error", "Trigger failed"))
        return result

    elif backend == "argyll":
        from backends.argyll_backend import read_xyz_async
        result = await read_xyz_async(
            _config.get("argyll_port"),
            spotread_path=_config.get("argyll_spotread_path", "spotread"),
            timeout=_config.get("argyll_timeout_s", 20.0),
            correction_path=_config.get("argyll_correction"),
            refresh_mode=_config.get("argyll_refresh_mode"),
            refresh_rate_hz=_config.get("argyll_refresh_rate_hz"),
            integration_mode=_config.get("argyll_integration_mode"),
        )
        if not result["ok"]:
            raise HTTPException(502, result.get("error", "Measurement failed"))
        return result


@app.post("/measure/sequence")
async def trigger_measure_sequence(body: dict, request: Request):
    """
    Trigger a sequence of arbitrary patch measurements in ZRO.

    Body: {"patches": [{nits, r, g, b, priority, label, rationale}, ...]}

    Sends each patch RGB stimulus to ZRO sequentially, triggering a measurement
    after each one. This supports the LLM-optimized patch density feature where
    patches are not from a fixed grid.

    Returns: {"accepted": int, "results": [...]}

    With backend="argyll" each successful result carries X, Y, Z, x, y.  The
    patch RGB is not sent to any pattern generator, so a reading describes
    whatever was on screen, not the requested colour.

    Stops before the next patch if the client has disconnected.
    """
    patches = body.get("patches", [])
    if not patches or not isinstance(patches, list):
        raise HTTPException(400, "Body must include a non-empty 'patches' list.")
    if len(patches) > 200:
        raise HTTPException(400, "Patch sequence too long (max 200).")

    backend = _config.get("backend", "pyautogui")
    logger.info(
        "Measurement sequence requested: %d patches (backend=%s)",
        len(patches),
        backend,
    )

    results = []
    for i, patch in enumerate(patches):
        if await request.is_disconnected():
            logger.warning(
                "Client disconnected; stopping sequence after %d of %d patches", i, len(patches),
            )
            break

        r = int(patch.get("r", 0))
        g = int(patch.get("g", 0))
        b = int(patch.get("b", 0))
        label = patch.get("label", f"RGB({r},{g},{b})")

        if backend == "pyautogui":
            from backends.pyautogui_backend import trigger_measurement
            result = await run_in_threadpool(
                trigger_measurement,
                window_title=_config["zro_window_title"],
                action=_config["measure_action"],
                key=_config.get("measure_key", "space"),
                coords=_config.get("measure_coords"),
                pre_delay_ms=_config.get("pre_trigger_delay_ms", 250),
            )
        elif backend == "remote_control":
            from backends.remote_control_backend import trigger_measurement
            result = await run_in_threadpool(
                trigger_measurement,
                host=_config["remote_control_host"],
                port=_config["remote_control_port"],
            )
        elif backend == "argyll":
            from backends.argyll_backend import read_xyz_async
            result = await read_xyz_async(
                _config.get("argyll_port"),
                spotread_path=_config.get("argyll_spotread_path", "spotread"),
                timeout=_config.get("argyll_timeout_s", 20.0),
                correction_path=_config.get("argyll_correction"),
                refresh_mode=_config.get("argyll_refresh_mode"),
                refresh_rate_hz=_config.get("argyll_refresh_rate_hz"),
                integration_mode=_config.get("argyll_integration_mode"),
            )
        else:
            result = {"ok": False, "error": f"Unknown backend: {backend!r}"}

        results.append({
            "index": i,
            "label": label,
            "rgb": [r, g, b],
            "ok": result.get("ok", False),
            "error": result.get("error"),
            "warning": result.get("warning") if result.get("ok") else None,
            # Only the argyll backend reads the meter here; the others just trigger it.
            **{k: result[k] for k in ("X", "Y", "Z", "x", "y") if result.get("ok") and k in result},
        })

        if not result.get("ok"):
            logger.warning("Patch %d (%s) failed: %s", i, label, result.get("error"))

    return {
        "accepted": len(patches),
        "results": results,
        "succeeded": sum(1 for r in results if r["ok"]),
    }


# ── Entry point ─────────────────────────────────────────────────────────────────

def main():
    global _config

    parser = argparse.ArgumentParser(description="ZRO Bridge — measurement trigger service")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(__file__).parent / "bridge.json",
        help="Path to bridge.json config file (default: bridge.json next to bridge.py)",
    )
    args = parser.parse_args()

    _config = load_config(args.config)

    logger.info("Starting ZRO Bridge on %s:%s (backend=%s)",
                _config["host"], _config["port"], _config["backend"])
    logger.info("ColourSpace window title match: %r", _config["zro_window_title"])

    uvicorn.run(app, host=_config["host"], port=_config["port"], log_level="warning")


if __name__ == "__main__":
    main()
