# Changelog

All notable changes to this project are documented here. Format loosely follows
[Keep a Changelog](https://keepachangelog.com/en/1.0.0/). This project doesn't
yet cut versioned releases, so entries live under `[Unreleased]` until that
changes.

## [Unreleased]

### Changed

- **`python server.py` now listens on loopback only and no longer auto-reloads (#880).**
  Use `uvicorn server:app --host 0.0.0.0` to opt in to LAN access on a trusted network.
- **TV-specific guidance comes from the profile (#894).** `TVProfile` has two new
  fields, `gamma_point_control` and `supports_adb_cms`, which replace checks for the
  U8G in the guidance code. U8G gamma advice now starts with the full TV name, and
  shared HDR instructions no longer mention the U8G.
- **Breaking: `u8g_gamma_control_plan` is now `per_point_gamma_control_plan` (#894).**
  Arguments and results are unchanged.
- `TVCAL_CMS_TOOL_DEX` sets the path of the `cms_tool.dex` helper used for ADB
  control (#894). The old sibling-checkout path is still the default.

### Removed

- **Removed the polling file-watcher fallback (#771).** `watchdog` is in
  `requirements.txt`, so the fallback never ran; without `watchdog` it lost any
  CSV written within about 0.1 s of starting a watch. The server now fails at
  import if `watchdog` is missing. `diagnostics.first_scan_done` is gone from
  `GET /api/watch/status`; it was always `false`.

- **Breaking: removed `merge_into_session` and `ZROImportResult.mid_measurements` (#706).**
  `merge_into_session` (and its `calibrator` re-export) had no production
  caller and used a different dedup key than the live import paths. Import
  through `SessionStore.import_zro_bytes` (manual upload) or the watch folder
  instead. Mid-calibration ramps are still available as
  `ZROImportResult.grayscale_passes[1:-1]`.

- **Breaking: removed public API symbols (#679, #683).** The `xyY_to_XYZ` /
  `XYZ_to_lab` alias wrappers are gone, along with their `calcore` and
  `calibrator` re-exports — use the canonical `xyY_to_xyz` / `xyz_to_lab`
  from `calcore` instead (identical signatures and math). `CalibrationReport`
  (and its `save_json` / `save_csv` / `save_html`) is gone from
  `calibrator`, as is the now-empty `calibrator/models.py` module — reports
  are built by `report_payload` → `render_report_html` / `render_report_pdf`
  in `calibrator/reports.py`. Update downstream scripts accordingly.

### Fixed

- **LightSpace Connect setup steps now match the vendor's instructions (#899).** The
  app connects to ColourSpace, not the other way round, and HDR patches come from a
  generated video clip; the measurement steps now say so too. The pre-calibration
  grayscale step names the selected pattern generator. Dogegen setup now opens
  ColourSpace's Network Server first, because Dogegen connects only once, at launch.

- **The file watcher stopped for good when its folder went away (#775).** If the
  watched folder was deleted, renamed or remounted, imports ended while status
  still said `watching: true`. The watch now recovers by itself and imports
  CSVs written in the meantime. During the outage, status reports
  `watching: false` with an error.

- **A fresh `docker compose up` never started the app (#770).** The LiteLLM image
  name did not exist, both health checks called a missing `curl`, and the app
  waited on the optional proxy. LiteLLM now uses the pinned
  `ghcr.io/berriai/litellm:v1.115.0`, its `fallbacks` config is valid, and its
  port is published on loopback only. LLM calls through it need
  `LITELLM_MASTER_KEY` set.

- **ΔE, gamma and CMS were scored against the configured peak (#723).** A panel
  inside the luminance gate's 5% tolerance then failed the gamma gate, and an
  HDR panel peaking below 1000 nits could never pass its top grayscale patches
  or CMS primaries. Scoring now uses the measured white (PQ:
  `min(measured, configured)`), falling back to the configured peak when there
  is no plausible reading. Grayscale ramps use their own white. The luminance
  gate still uses the configured target. Reports for existing sessions are
  re-scored when viewed; ΔE already stored in history is not.

- **`suggested_patches` step was a dead end (#638).** The step is in
  `STEPS_ORDER` and rendered clickable in the Phase rail (reachable via
  `jump_to_step` from report), but `next_step` had no branch for it and
  `prev_step`'s transitions dict had no entry — both returned 400, leaving the
  SuggestedPatches page's Continue/Back buttons broken. Continue now goes to
  `report`; Back now goes to `post_grayscale`.

- **HDR10/PQ gamma phase could never converge (#656).** `assess_convergence()`
  gated the `gamma` phase solely on `gamma_deviation`, which `analyze()` only
  populates for power-law/BT.1886 (SDR) sessions — PQ/ST.2084 sessions
  populate `pq_err_midtones` instead, so the gate was permanently
  unsatisfiable for HDR content, even with perfect ST.2084 tracking. The
  reactive settings loop (`POST /api/session/{sid}/next-settings`) would burn
  every adjustment round and report a false "hardware ceiling" instead of
  short-circuiting to `next_step="verify"`. The gamma gate now checks
  whichever tracking metric the session's EOTF actually produces —
  `gamma_deviation` for power-law sessions, or the new `pq_error` (percent)
  for PQ sessions, gated by a new `max_pq_error_pct` threshold (default
  5.0%). `ConvergenceAssessment.to_dict()` (and therefore the `next-settings`
  response's `convergence` block) gains a new `pq_error` key alongside
  `gamma_deviation`; SDR/power-law behavior is unchanged.

- **`.prefs.json` mistakenly created as a directory.** Docker/Unraid bind
  mounts of a single host file that doesn't exist yet get created as a
  directory instead, which previously made every preferences load and save
  fail (`IsADirectoryError`) for the life of the container. Startup now
  detects an empty directory at the prefs path, removes it, and lets prefs
  load/save normally again; a non-empty directory (or one that can't be
  removed) now logs a clear, actionable warning instead of a bare traceback.

- **Prefs never persisted when `.prefs.json` was bind-mounted directly.**
  Docker/Unraid single-file bind mounts turn `.prefs.json` into a mount
  point, and mount points can't be replaced via `rename()` — so the atomic
  `.prefs.tmp` → `.prefs.json` swap failed every single save with
  `[Errno 16] Device or resource busy`, silently discarding every
  preference change. `.prefs.json` now lives inside its own `.prefs/`
  directory (`server.py:_PREFS_DIR`), and the Unraid template's "Prefs dir"
  config maps that directory instead of the file, so the mount point sits
  above the file Docker/Unraid never needs to swap. `_save_prefs()` also
  falls back to a direct (non-atomic) write if it ever hits `EBUSY` again,
  for deployments still bind-mounting the file itself.
  **Migration:** existing Unraid installs should update the template (path
  mapping changes from `/app/.prefs.json` to `/app/.prefs`) and move their
  host-side `.prefs.json` into the new `.prefs/` folder, e.g.
  `mkdir -p /mnt/user/appdata/tv-calibration/.prefs && mv /mnt/user/appdata/tv-calibration/.prefs.json /mnt/user/appdata/tv-calibration/.prefs/.prefs.json`.
  Skipping this just means preferences reset to defaults once — nothing
  else breaks.

- **Unraid template icon not displaying.** The template's `<Icon>` pointed at
  `frontend/public/favicon.svg`; Unraid's Docker Manager doesn't render SVG
  icons, so the app showed no icon at all. Added `frontend/public/icon.png` —
  a 256×256 raster rendering of the same mark — and pointed the template at
  it instead.

- **`DOGEGEN_AGENT_URL`/`ZRO_BRIDGE_URL` unreachable over Tailscale.** A
  container on a plain bridge network (the Unraid template's default) has no
  access to Tailscale's MagicDNS resolver, so a `.ts.net` hostname in either
  variable resolves fine from your laptop but fails to resolve from inside
  the container. Documented the fix (use the Windows PC's Tailscale IP, or
  add `--dns=100.100.100.100` to Extra Parameters) in the README's
  split-host troubleshooting section and the Unraid template's field
  description.

- **`ZRO_BRIDGE_URL` missing from the Unraid template.** It was already a
  documented Compose env var for full split-host setups, but Unraid users
  had no guided Config field for it — only `DOGEGEN_AGENT_URL` was exposed.
  Added a matching "ZRO Bridge URL" field to `unraid-template.xml`.

### Added

- **Direct-drive Dogegen — no ColourSpace required.** The
  [Dogegen Companion Agent](tools/dogegen-agent/README.md) can now push an
  arbitrary RGB patch straight to Dogegen over the Light
  Illusion Network Protocol (which Dogegen calls "Resolve"), via a new
  `POST /patch` endpoint — previously the agent could only start/stop
  Dogegen and left patch sequencing to ColourSpace. Combined with the
  ArgyllCMS direct-meter backend (#520), the app can own pattern → measure
  → compute → tell-user end to end with no ColourSpace/ZRO license running
  at all. Works out of the box with Dogegen's own built-in connection
  default — no extra configuration needed for the common case. See
  [Direct-drive Dogegen](tools/dogegen-agent/README.md#direct-drive-dogegen-no-colourspace).
  (#630)

- **Split-host Dogegen support.** If you're moving the backend to Docker/Unraid
  while keeping Dogegen on a Windows PC: install the
  [Dogegen Companion Agent](tools/dogegen-agent/README.md) on that PC and set
  `DOGEGEN_AGENT_URL` (env var, `.prefs.json`, or the Dogegen card's new
  "Agent URL" field, which includes a "Test" button to check reachability
  before saving) to point at it. The backend then proxies Dogegen
  start/stop/status over HTTP instead of spawning a local process. Same-host
  installs need no changes — leave `DOGEGEN_AGENT_URL` unset to keep today's
  local-`Popen` behavior. See
  [README: Dogegen — same-host vs. split-host](README.md#dogegen-same-host-vs-split-host).
  (#585)
