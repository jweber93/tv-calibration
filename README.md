# Calibration Helper

**A guided, step-by-step TV calibration assistant built around ColourSpace ZRO.**

Calibration Helper walks you through a full display calibration — from baseline grayscale to white balance, gamma, and color management — importing your ZRO measurements automatically and telling you exactly what to turn and by how much at every step. When you're done, it generates a polished PDF report showing before/after results.

---

## What It Does

Professional TV calibration involves a dozen distinct measurement phases, hundreds of adjustments, and a lot of back-and-forth between your measurement software and your TV's service menu. Calibration Helper replaces the spreadsheets and mental bookkeeping with a structured web app that:

- **Guides you through each phase in order** — Pre-Grayscale → Luminance → White Balance → Gamma → Color Tuner → Post-Grayscale → Report
- **Imports measurements automatically** — point it at your ColourSpace ZRO export folder and it picks up every CSV the moment ZRO writes it
- **Computes exactly what to adjust** — for white balance, it tells you which Gain/Offset knob to move and by how much; for the color tuner it targets hue, saturation, and brightness per primary
- **Tracks quality gates** — flags when ΔE, CCT, or gamma are out of acceptable range so you know when a phase is done vs. when to keep adjusting
- **Exports a full PDF report** — stat cards, pre/post ΔE charts, gamma curve, and measurement tables in a single shareable document

It supports two hardware paths out of the box — **Dogegen** (PC-based HDR10 pattern generator) and **LightSpace Connect** (Apple TV) — and can drive some TVs directly over ADB.

---

## Screenshots

> Run the app, open [http://localhost:8000](http://localhost:8000), and create a session to see the full workflow.

---

## Architecture

```mermaid
flowchart TD
    Browser["Browser\nReact SPA"]

    subgraph Frontend["Frontend (React + Vite)"]
        Pages["9-Step Page Components\nSetup → Select Mode → Prepare\n→ Pre-Cal → Luminance → WB\n→ Gamma → Color Tuner → Report"]
        Hooks["useSession hook\nSSE listener · polling"]
        Charts["Chart.js\nCIE scatter · ΔE · Gamma"]
        Pages --- Hooks
        Pages --- Charts
    end

    subgraph Backend["Backend (FastAPI)"]
        API["REST API\n/api/session · /import · /report\n/dogegen · /adb · /llm"]
        SSE["SSE broadcaster\n/events/{sid}"]
        API --- SSE
    end

    subgraph Calibrator["calibrator/"]
        Session["session.py\nstate machine · step logic"]
        Guidance["guidance.py\nWB hints · CMS targets"]
        Quality["quality.py\nΔE · CCT · gamma gates"]
        Watcher["file_watcher.py\nauto-import on CSV write"]
        Reports["reports.py\nHTML · PDF via WeasyPrint"]
        CSVAdapter["csv_adapter.py\ngeneric CSV → session buckets"]
        Utils["utils.py\nstimulus · ΔE · rating helpers"]
        Session --- Guidance
        Session --- Quality
        Session --- Watcher
        Session --- Reports
        Session --- CSVAdapter
    end

    subgraph Calcore["calcore/"]
        Analysis["analysis.py\nΔE 2000 · gamma · PQ error"]
        Colour["colour.py\nXYZ ↔ Lab · CCT · chromaticity"]
        EOTF["eotf.py\nPQ · BT.1886 · γ2.2"]
        LLM["llm.py\nOpenAI-compatible client"]
        Spaces["spaces.py\nRGB↔XYZ matrices · primaries"]
        Targets["targets.py\ntarget XYZ per patch"]
        CSVImport["csv_import.py\ngeneric CSV parser"]
        Analysis --- Colour
        Analysis --- EOTF
        Analysis --- Spaces
        Analysis --- Targets
    end

    Storage[(".sessions/\nJSON session files")]
    Prefs[(".prefs/.prefs.json\nuser preferences")]

    subgraph External["External Integrations"]
        ZRO["ColourSpace ZRO\nmeasurement software"]
        Dogegen["Dogegen\nHDR10 pattern generator"]
        LSConnect["LightSpace Connect\nApple TV patterns"]
        ADB["ADB\nTV direct control"]
        LLMEndpoint["LLM Endpoint\nOllama · LiteLLM · OpenAI"]
        Colorimeter["Colorimeter"]
    end

    Browser <-->|HTTP| Frontend
    Frontend <-->|REST + SSE| Backend
    Backend --> Calibrator
    Backend --> Calcore
    Calibrator --> Calcore
    Backend <--> Storage
    Backend <--> Prefs
    Watcher -->|detects new CSV| ZRO
    Backend -->|subprocess| Dogegen
    Backend -->|network API| LSConnect
    Backend -->|adb commands| ADB
    LLM -->|HTTP| LLMEndpoint
    ZRO --> Colorimeter
    Dogegen -->|HDMI patterns| ZRO
    LSConnect -->|HDMI patterns| ZRO
```

---

## Calibration Workflow

Each session moves through nine sequential steps. You can jump back to any completed step by clicking it in the progress bar.

| Step | What Happens |
|---|---|
| **Select Mode** | Choose SDR, HDR10, or Dolby Vision. Sets the target EOTF, color gamut, and peak luminance. |
| **Prepare** | TV-specific checklist: picture mode to select, settings to reset, service menu notes. Pattern generator and measurement settings configured here. |
| **Pre-Grayscale** | Baseline 0–100% gray ramp. Establishes your starting ΔE and gamma before any adjustments. |
| **Luminance** | Set black level, white clipping, and peak brightness. Guided by a luminance quality gate. |
| **White Balance** | Two-point white balance using 80% (Gain) and 30% (Offset) patches. Gives you per-channel adjustment directions. |
| **Gamma** | Quick (4-point) or fine (21-point) gamma tracking. Shows effective gamma deviation from target at each stimulus step. |
| **Color Tuner** | CMS adjustments for all six primaries and secondaries (Red, Green, Blue, Cyan, Magenta, Yellow). |
| **Post-Grayscale** | Verification ramp after all adjustments. Compares to the pre-cal baseline. |
| **Report** | Full calibration summary with improvement percentage, downloadable as PDF or HTML. |

---

## Requirements

### Software

- **Python 3.11+**
- A measurement backend — either:
  - **ColourSpace ZRO** or **ColourSpace Zero** (paid) — [LightIllusion](https://www.lightillusion.com/), triggered via the ZRO Bridge, or
  - **ArgyllCMS** (free, open-source) — [argyllcms.com](https://www.argyllcms.com/), read directly via the Bridge's `spotread` backend (see [ArgyllCMS Direct-Meter Backend](#argyllcms-direct-meter-backend-no-paid-products) — no ColourSpace license required)
- A modern browser (Chrome or Edge recommended)

### Hardware

One of the following pattern generator setups:

| Generator | Description |
|---|---|
| **Dogegen** | PC application that generates HDR10 test patterns over HDMI. Recommended for HDR10 calibration on Windows. |
| **LightSpace Connect** | Apple TV app that sends patches from ColourSpace. Free tier supports up to 25 patches; paid tier is unlimited. |

A colorimeter or spectrophotometer supported by ColourSpace ZRO or ArgyllCMS (i1Display, i1Pro, Colorimetry Research, Klein K10-A, etc.).

---

## Installation

### 1. Clone the Repository

```bash
git clone https://github.com/jweber93/tv-calibration.git
cd tv-calibration
```

### 2. Create a Virtual Environment

```bash
python -m venv .venv

# Windows
.venv\Scripts\activate

# macOS / Linux
source .venv/bin/activate
```

### 3. Install Dependencies

```bash
pip install --upgrade pip
pip install -r requirements.txt
```

> **WeasyPrint on Windows** — PDF export uses WeasyPrint 60+, which bundles its own rendering libraries and does not require a separate GTK install. `pip install weasyprint` is sufficient.

### 4. Start the Server

```bash
uvicorn server:app --host 0.0.0.0 --port 8000
```

Open **[http://localhost:8000](http://localhost:8000)** in your browser.

The server can also be bound to `localhost` only if you don't need LAN access:

```bash
uvicorn server:app --port 8000
```

---

## Docker

The repository ships with a `Dockerfile` and `docker-compose.yml` that run the FastAPI backend, LiteLLM proxy, and a Samba share (for ZRO CSV auto-import from Windows) as a single composed stack.

A pre-built image is published to GitHub Container Registry on every push to `main` and every version tag:

```
ghcr.io/jweber93/tv-calibration:latest
ghcr.io/jweber93/tv-calibration:v1.2.3   # tagged releases
```

### Docker Compose (recommended)

```bash
git clone https://github.com/jweber93/tv-calibration.git
cd tv-calibration

# Optional: supply both keys to enable cloud LLM routing
export OPENROUTER_API_KEY=sk-or-...
export LITELLM_MASTER_KEY="sk-$(openssl rand -hex 32)"

docker compose up -d
```

Open **[http://localhost:8000](http://localhost:8000)** in your browser.

**Services:**

| Service | Port(s) | Description |
|---|---|---|
| `calcore-server` | 8000 | FastAPI backend + web UI |
| `litellm` | 4000 (host loopback only) | LiteLLM routing proxy (AI assistant, optional; the app starts without it) |
| `samba` | 139, 445 | Network share exposing the ZRO drop folder to Windows |

**Persistent volumes:**

| Volume | Container path | Contents |
|---|---|---|
| `calcore-data` | `/app/data` | Sessions, calibration history, preferences |
| `calcore-zro` | `/data/zro-drops` | ZRO CSV auto-import drop folder |

**Connecting ColourSpace ZRO (Windows):**

Map a network drive to `\\<host-ip>\zro-drops` (user: `zro`, password: `zro`). In ColourSpace ZRO, set the export folder to that drive. On the app's Prepare page, set the Watch Folder to `/app/data/zro-drops` — new CSVs will be picked up automatically the moment ZRO writes them.

**AI assistant:**

If you have an OpenRouter API key, set it and a LiteLLM master key before running `docker compose up`:

```bash
export OPENROUTER_API_KEY=sk-or-...
export LITELLM_MASTER_KEY="sk-$(openssl rand -hex 32)"
echo "$LITELLM_MASTER_KEY"   # enter this as the API key in the app
docker compose up -d
```

Then in the AI Assistant section on the Prepare page, set the endpoint to `http://litellm:4000`, the model to `tvcal-analyst`, and the API key to your `LITELLM_MASTER_KEY`. Use the service name rather than `localhost`: the backend container makes the calls. Without a master key the proxy still starts, but answers 401 to every LLM call. The LiteLLM proxy routes to Claude Sonnet via OpenRouter and falls back to a local Ollama instance if the cloud is unavailable.

### Standalone container (no LiteLLM or Samba)

Pull the published image or build locally:

```bash
# Pull from GHCR (no build required)
docker pull ghcr.io/jweber93/tv-calibration:latest

docker run -d --name tv-cal \
  -p 8000:8000 \
  -v calcore-data:/app/data \
  -e LITELLM_ENDPOINT= \
  -e LITELLM_MODEL= \
  ghcr.io/jweber93/tv-calibration:latest

# Or build locally from source
docker build -t tv-calibration/calcore-server:latest .
docker run -d --name tv-cal \
  -p 8000:8000 \
  -v calcore-data:/app/data \
  tv-calibration/calcore-server:latest
```

AI features require a separately-reachable LLM endpoint; set `LITELLM_ENDPOINT` and `LITELLM_MODEL` when you have one.

### Environment variables

| Variable | Default | Description |
|---|---|---|
| `LITELLM_ENDPOINT` | *(empty)* | URL of the LiteLLM proxy or any OpenAI-compatible endpoint |
| `LITELLM_MODEL` | *(empty)* | Model name to send in chat completion requests |
| `ZRO_BRIDGE_URL` | *(empty)* | URL of the ZRO Bridge for triggered measurements |
| `DOGEGEN_PATH` | *(empty)* | Path to the Dogegen executable, for same-host setups only (see below) |
| `DOGEGEN_AGENT_URL` | *(empty)* | URL of a [Dogegen Companion Agent](tools/dogegen-agent/README.md) for split-host setups (see below) |
| `OPENROUTER_API_KEY` | *(empty)* | OpenRouter API key (read by the LiteLLM service) |
| `LITELLM_MASTER_KEY` | *(empty)* | Key clients must send to the LiteLLM service; required for LLM calls |
| `TZ` | `UTC` | Timezone for the Samba sidecar |

### Dogegen: same-host vs. split-host

Dogegen is a Windows GUI application that needs a real desktop, GPU, and HDMI output — it cannot run inside the Linux backend container.

- **Same-host** (backend and Dogegen on the *same* Windows PC, e.g. via Docker Desktop + WSL2): bind-mount `Dogegen.exe` into the container and set `DOGEGEN_PATH` to that in-container path, exactly as before. The backend launches it directly with `subprocess.Popen`.
- **Split-host** (backend in Docker on a different machine — e.g. Unraid — while Dogegen stays on the Windows PC): a bind-mounted `.exe` path does nothing, since a Linux container cannot execute a Windows binary and cannot spawn a process on a different physical machine. Instead, run the **[Dogegen Companion Agent](tools/dogegen-agent/README.md)** on the Windows PC (`tools/dogegen-agent/start.bat`) and point the backend at it with `DOGEGEN_AGENT_URL=http://<windows-pc-ip>:7071` (env var, `.prefs.json`, or the Agent URL field on the Dogegen card in the app). The backend then proxies start/stop/status to the agent over HTTP instead of managing a local process. Leave `DOGEGEN_AGENT_URL` empty to keep today's same-host behavior unchanged.

### Full split-host: math + UI in Docker, spectrometer + Dogegen on a Windows PC

This is the topology for running the container on a server/NAS with no hardware attached at all — no USB meter, no GPU, no HDMI output — while a Windows PC next to the TV owns both physical devices. The container never touches either device directly; it only makes outbound HTTP calls to whatever `ZRO_BRIDGE_URL` / `DOGEGEN_AGENT_URL` point at.

| Windows PC (has the meter + GPU/HDMI) | Container (has neither) |
|---|---|
| **[ZRO Bridge](tools/zro-bridge/)** (`bridge.py`) — reads the meter, either by triggering ColourSpace ZRO or directly via ArgyllCMS `spotread` (see [ArgyllCMS Direct-Meter Backend](#argyllcms-direct-meter-backend-no-paid-products) if you don't have a ColourSpace license) | `calcore-server` — session state, ΔE/gamma/PQ math, report generation, the web UI |
| **[Dogegen Companion Agent](tools/dogegen-agent/README.md)** (`agent.py`) — starts/stops Dogegen, reports status, and (see [Dogegen Integration](#dogegen-integration)) can push patches to it directly over the Resolve protocol with no ColourSpace involved | Calls both services over HTTP; never spawns a local process or opens a serial/USB port |

**Where ArgyllCMS sits:** `spotread` is a command-line tool, not a service — it must run on the same physical machine as the USB-connected meter, because that's an OS/USB-driver constraint, not something you can configure around. It never runs in the container. When the Bridge's `bridge.json` has `"backend": "argyll"`, the Bridge itself (running on the Windows PC) shells out to `spotread` as a local subprocess, parses the XYZ reading, and returns it over the same `GET /status` / `POST /measure` HTTP endpoints it always exposes. The container only ever receives JSON over HTTP — it never sees the meter, the serial/USB port, or the `spotread` process itself.

Setup:

1. On the Windows PC, get both companion services running (one process handles both — see [Windows Companion](tools/windows-companion-tools/)). Either:
   - **Download and run** — grab `windows-companion-tools.zip` from the [Releases page](https://github.com/jweber93/tv-calibration/releases), unzip, copy `bridge.example.json` → `bridge.json` and `agent.example.json` → `agent.json` (set `"backend"` in `bridge.json` to `"argyll"` if you're using ArgyllCMS instead of ColourSpace), then double-click `companion.exe`. No Python install required.
   - **Run from source** — `tools/windows-companion-tools/start.bat` (copies both example configs on first run). Requires Python 3.10+.
   - Confirm both are reachable before wiring up the container, so you fail fast if one didn't start:
     ```bash
     curl http://<windows-pc-ip>:7070/status && echo "✓ ZRO Bridge"
     curl http://<windows-pc-ip>:7071/status && echo "✓ Dogegen Agent"
     ```
2. On the Docker host, point the container at both before (or after) starting it:
   ```bash
   export ZRO_BRIDGE_URL=http://<windows-pc-ip>:7070
   export DOGEGEN_AGENT_URL=http://<windows-pc-ip>:7071
   docker compose up -d
   ```
   Both can also be set later from the app's Bridge/Dogegen cards, or in `.prefs.json`, without restarting the container.
3. Leave `DOGEGEN_PATH` empty — it's a same-host-only setting and is ignored whenever `DOGEGEN_AGENT_URL` is set.

**Troubleshooting split-host:**

- **"Agent unreachable" / "Cannot reach Dogegen Companion Agent"** — the container could reach the URL at config time but can't now, or never could. Re-run the two `curl` checks above from the Docker host itself (not from your laptop) — same-LAN doesn't guarantee same-subnet/VLAN reachability.
- **Windows Firewall blocking the ports** — `start.bat` binds `0.0.0.0:7070`/`0.0.0.0:7071`, but a fresh Windows Firewall prompt (or a Domain/Public network profile) can silently block inbound connections from other hosts. Allow inbound TCP 7070 and 7071 for `python.exe` (or add a rule for the ports directly).
- **`DOGEGEN_PATH` set alongside `DOGEGEN_AGENT_URL`** — harmless but confusing: whenever `DOGEGEN_AGENT_URL` is non-empty the backend proxies to the agent unconditionally and never looks at `DOGEGEN_PATH`, so a stale value won't break anything, but clear it anyway to avoid wondering which path is actually in effect.
- **Bridge reachable but reads fail** — check the Bridge's own `backend` setting in `bridge.json` (`pyautogui` / `remote_control` / `argyll`) matches what you actually have running (ColourSpace ZRO vs. ArgyllCMS) — a reachable-but-misconfigured Bridge returns a clean error rather than a connection failure, so `curl .../status` succeeding doesn't guarantee a measurement will.
- **Reaching the Windows PC over Tailscale (e.g. container on Unraid)** — use the PC's Tailscale IP (`100.x.y.z`, from `tailscale ip` on that PC) in `ZRO_BRIDGE_URL` / `DOGEGEN_AGENT_URL`, not its `.ts.net` MagicDNS name. A container on a plain bridge network doesn't have access to Tailscale's DNS resolver, so the MagicDNS hostname resolves fine from your laptop but fails to resolve from inside the container. If you'd rather keep using the MagicDNS name, add `--dns=100.100.100.100` to the container's run args (Unraid: Extra Parameters) so it can reach Tailscale's resolver.

Everything else — the workflow, session state, quality gates, reports — runs from the container exactly as in a same-host install; the only difference is two lightweight Windows services sitting between it and the physical hardware.

> **ADB TV auto-apply is not part of this split yet.** ADB commands run from wherever `server.py` runs, so in this topology that's the container — which would need network line-of-sight to the TV's ADB port and the `adb` client installed. Neither is wired up today: the container image doesn't ship `adb`, and there's no companion-agent equivalent for it. Manual OSD entry is unaffected; only the ADB "auto-apply" convenience path is out of scope for now.

---

## Unraid

An Unraid container template (`unraid-template.xml`) is included in the repository and registered at its `<TemplateURL>`, so it will appear in **Community Applications** automatically.

The image is published to `ghcr.io/jweber93/tv-calibration:latest` — no local build required.

### Install on Unraid via Community Applications

Search for **tv-calibration** in the Community Applications plugin and click Install. The template pre-fills all paths; you only need to set the **ZRO Drops Share** path to match your ColourSpace export directory.

### Manual install on Unraid

1. In the Unraid web UI go to **Docker → Add Container** and fill in:

   | Field | Value |
   |---|---|
   | **Name** | `tv-calibration` |
   | **Repository** | `ghcr.io/jweber93/tv-calibration:latest` |
   | **Network type** | Bridge |
   | **Port** | `8000 → 8000 (TCP)` |

3. Add the following path mappings:

   | Container path | Host path | Required |
   |---|---|---|
   | `/data/zro-drops` | e.g. `/mnt/user/downloads/zro-drops` | Yes — ZRO CSV drop folder |
   | `/app/.sessions` | `/mnt/user/appdata/tv-calibration/.sessions` | Recommended |
   | `/app/.calibration-history` | `/mnt/user/appdata/tv-calibration/.calibration-history` | Recommended |
   | `/app/.prefs` | `/mnt/user/appdata/tv-calibration/.prefs` | Recommended |

   There is no path mapping for Dogegen — Unraid is a Linux host, so it can never bind-mount or execute a Windows `Dogegen.exe` directly. See "Dogegen on Unraid" below.

4. Click **Apply**. Open `http://<UNRAID_IP>:8000` in your browser.

**ZRO watch folder on Unraid:**

Expose the `/mnt/user/downloads/zro-drops` directory as an Unraid SMB share (User Shares → Add Share, or enable an existing share). On your Windows machine, map that share as a network drive and point ColourSpace ZRO's export folder to it. The app's Watch Folder on the Prepare page should match the container path (`/data/zro-drops`).

**Dogegen on Unraid (split-host):**

Since Unraid runs Linux, Dogegen must stay on a separate Windows PC and be controlled over the network — a bind-mounted `.exe` path will not run. Install the **[Dogegen Companion Agent](tools/dogegen-agent/README.md)** on that Windows PC (`tools/dogegen-agent/start.bat`), then set `DOGEGEN_AGENT_URL` on the `tv-calibration` container to `http://<WINDOWS_PC_IP>:7071` — either as an extra parameter (`-e DOGEGEN_AGENT_URL=http://<WINDOWS_PC_IP>:7071`) or via the template's **Dogegen Agent URL** field. The app's Dogegen card also lets you set/change this URL at runtime without restarting the container.

The spectrometer follows the same shape: rather than passing a USB meter through to Unraid, run the **[ZRO Bridge](tools/zro-bridge/)** on that same Windows PC and set `ZRO_BRIDGE_URL` to `http://<WINDOWS_PC_IP>:7070`. See [Full split-host](#full-split-host-math--ui-in-docker-spectrometer--dogegen-on-a-windows-pc) for the combined setup.

**AI assistant on Unraid:**

Run the LiteLLM proxy as a separate Unraid container (`ghcr.io/berriai/litellm:v1.115.0`) with the `litellm_config.yaml` from the repo mounted at `/app/litellm_config.yaml`, the arguments `--config /app/litellm_config.yaml --port 4000`, and `LITELLM_MASTER_KEY` set to a strong random key (LiteLLM will not start with an empty one). Set the `LITELLM_ENDPOINT` variable in the tv-calibration container to `http://<UNRAID_IP>:4000`.

---

## Quick Start

1. **Start the server** and open [http://localhost:8000](http://localhost:8000)
2. **Create a session** — enter your TV model name and select a mode (SDR, HDR10, or Dolby Vision)
3. **Work through Prepare** — select your pattern generator, configure measurement settings, and follow the TV checklist
4. **Start the Watch Folder** — point it at your ColourSpace export directory so measurements import automatically
5. **Measure and advance** — each step tells you what to measure in ColourSpace; once the CSV lands, the app imports it and evaluates your results
6. **Follow the guidance** — at White Balance and Color Tuner steps, the app calculates adjustments and tells you what to change
7. **Finish at Report** — download your PDF

---

## Feature Details

### Automatic CSV Import

The Watch Folder monitors a directory for new ColourSpace ZRO `.csv` files. When ZRO finishes a measurement sequence and writes the file, the app detects it within seconds and imports it into the active session step — no manual upload required.

You can also drag-and-drop a CSV onto the upload zone or use the **Measure** button with the ZRO Bridge to trigger a measurement from within the app.

Configure the watch path on the Prepare page. The path persists across sessions. If the folder disappears (a dropped share, say), the watch card shows an error and watching resumes on its own once the folder is back.

### ZRO Bridge

The ZRO Bridge lets ColourSpace ZRO trigger a measurement from within the app workflow. Set up a post-measurement webhook in ZRO pointing to `http://localhost:7070/measure` and the app's **Measure** button will fire ZRO's next patch sequence on click.

The Bridge status indicator in the header bar shows whether the connection is live (green) or unreachable (red).

> **Note — Remote Control backend:** The `tools/zro-bridge/backends/remote_control_backend.py` stub is **experimental and not ready for use**. The Light Illusion Integration Protocol format has not been obtained, so `trigger_measurement()` always returns an error. The webhook path (above) is the working integration method.

### ArgyllCMS Direct-Meter Backend (No Paid Products)

The Bridge can read a colorimeter or spectrophotometer **directly via [ArgyllCMS](https://www.argyllcms.com/)'s `spotread`**, instead of triggering ColourSpace ZRO. This removes ZRO/ColourSpace from the measurement loop entirely — useful if you don't have a ColourSpace license, since ArgyllCMS is free and open-source. Supported meters include i1Display, i1Pro, Klein K10-A, and Colorimetry Research devices.

**1. Install ArgyllCMS**

Download a release from [argyllcms.com](https://www.argyllcms.com/) (or your distro's `argyll` package) and make sure `spotread` is reachable:

```bash
# Linux/macOS: unpack the release, then either add its bin/ dir to PATH,
# or point bridge.json at the full executable path (see below).
spotread -? # should print usage/help, not "command not found"
```

**2. Linux meter permissions (udev)**

On Linux, USB meters usually aren't readable by a normal user until udev grants access. ArgyllCMS's release archive ships udev rule files under its `usb/` (or `linux/`) subdirectory (e.g. `55-Argyll.rules`):

```bash
sudo cp <argyll-release-dir>/usb/*.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules
sudo udevadm trigger
# Unplug and replug the meter so the new rule takes effect.
```

If `spotread -?` still can't see the instrument after that, unplug/replug once more, or add your user to the group the rule assigns (commonly `plugdev`) and re-login. Windows and macOS don't need this step — Windows uses the instrument driver bundled with the ArgyllCMS installer, and macOS meters work over the standard USB HID/serial stack.

**3. Select the backend in `bridge.json`**

Copy `tools/zro-bridge/bridge.example.json` to `bridge.json` and set:

```json
{
  "backend": "argyll",
  "argyll_spotread_path": "spotread",
  "argyll_port": null,
  "argyll_timeout_s": 20.0,
  "argyll_correction": null,
  "argyll_refresh_mode": null,
  "argyll_refresh_rate_hz": null,
  "argyll_integration_mode": null
}
```

- `argyll_spotread_path` — leave as `"spotread"` to resolve via PATH, or set a full path if it isn't on PATH.
- `argyll_port` — the serial/USB port `spotread -c` should use. Leave `null` to auto-detect (most USB meters); set it explicitly if you have multiple meters attached.
- `argyll_correction` — path to a CCMX/CCSS meter-correction file (see below).
- `argyll_refresh_mode`, `argyll_refresh_rate_hz`, `argyll_integration_mode` — refresh-timing tuning for flicker-prone panels (see below). All default to `null`, which reproduces the original `spotread -e -O` read exactly.

**4. Meter discovery and selection**

With `backend: "argyll"` and the Bridge running, the app can list and persist which detected instrument to use:

```
GET  /api/zro/bridge/instruments   → { instruments: [{index, name}, ...], selected_port, correction_path,
                                        refresh_mode, refresh_rate_hz, integration_mode }
POST /api/zro/bridge/instrument    { port, instrument_name?, correction_path?,
                                      refresh_mode?, refresh_rate_hz?, integration_mode? }
```

The selection (correction path and refresh-timing settings included) is saved to the app's `.prefs.json` under `argyll.*` (`argyll.port` / `argyll.instrument_name` / `argyll.correction_path` / `argyll.refresh_mode` / `argyll.refresh_rate_hz` / `argyll.integration_mode`) so it survives app restarts, and is pushed to the Bridge immediately if it's reachable; if the Bridge is offline the choice still saves and is re-applied the next time the app reconnects. In the app itself, these controls live in the Argyll meter card on the Prepare page's instrument panel, alongside the meter/port picker and correction-file field.

**5. CCMX/CCSS meter correction**

Modern wide-gamut panels (QD-OLED, WOLED, QD-LCD) need a per-panel spectral correction for **colorimeters** (i1Display and similar) to read accurately — spectrophotometers (i1Pro) do not need one. Acquire a `.ccmx`/`.ccss` file for your meter/panel combination and set its path via `argyll_correction` in `bridge.json` or `correction_path` in the `POST /api/zro/bridge/instrument` call above. If a colorimeter takes a reading with no correction configured, `spotread`'s output is checked for a missing-correction warning and it's surfaced back through the reading result (`warning` field) rather than failing silently.

**6. Refresh-timing tuning for flicker-prone panels**

`spotread`'s default adaptive-integration read timing assumes a steady-state light source. Some panels don't hold still: PWM-dimmed backlights, some VA/edge-lit LCDs, and other displays with periodic brightness modulation can beat against that timing and bias or add noise to a reading. Three opt-in settings tune `spotread`'s `-Y` refresh-timing flags for exactly this — all default to unset, which is byte-for-byte the original `-e -O` command:

- **`argyll_refresh_mode`** (`"refresh"` / `"non_refresh"` / unset) — passes `-Y r` or `-Y n`, forcing spotread's refresh vs. non-refresh measurement mode instead of relying on the instrument's own display-type default. Use `"refresh"` for panels with periodic backlight modulation (PWM dimming, CRT-like behavior); use `"non_refresh"` for steady-state panels (most modern LCD/OLED without PWM dimming).
- **`argyll_refresh_rate_hz`** (number or unset) — passes `-Y R:<rate>`, overriding spotread's auto-measured refresh-rate calibration with a known value. Useful when auto-detection is unreliable; set it to the panel's PWM dimming frequency if you know it (check the TV's service menu or manufacturer documentation — this varies by model and is not always the panel's native refresh rate).
- **`argyll_integration_mode`** (`"non_adaptive"` / `"averaging"` / unset) — passes `-Y A` (fixed, non-adaptive integration time — faster, but can be less accurate at low light levels) or `-Y a` (the instrument's averaging mode, where the connected meter supports it).

To identify the right settings for a given TV: start with everything unset and take a few readings at a fixed patch to check for noise or drift. If readings are noisy or drift over repeated measurements of the same patch, try `argyll_refresh_mode: "refresh"` first (most likely culprit on PWM-dimmed panels); if the panel's PWM/refresh frequency is known, add `argyll_refresh_rate_hz`; if readings are still noisy at low light levels, try `argyll_integration_mode: "averaging"` if your meter supports it. These flags are verified against the installed ArgyllCMS version's `spotread -?` output — if a flag is rejected by your version, `spotread` fails loudly with a clear `spotread_error` rather than silently misreading.

> **Requires ArgyllCMS v3.x+** for `spotread`'s `-Y` sub-flags. Older Argyll releases don't support them and will reject any of these three settings with a `spotread_error` — leave them unset if you're on an older version.

**Graceful "ArgyllCMS not found" handling** — if `spotread` isn't on PATH/at the configured path, or no meter is detected, `GET /api/zro/bridge/status` still returns `200` with `spotread_found: false` (or a `no_meter` error type from a triggered read) and a human-readable message instead of a crash, so the UI can show a clear "install ArgyllCMS" / "check the meter connection" prompt rather than a generic failure.

### Dogegen Integration

When Dogegen is selected as the pattern generator, the app manages the Dogegen process directly:

- Starts and stops Dogegen automatically when you enter and leave measurement steps
- Configures the recommended settings for HDR10: ST2084 Rec.2020, 10 bpc, RGB 4:4:4 Full, 10% window
- Shows a status indicator in the header bar (green when running and ready)

Configure the Dogegen executable path and signal settings in the **Dogegen Companion** card on the Prepare page. If Dogegen runs on a separate machine from the backend (e.g. backend in Docker on Unraid, Dogegen on a Windows PC), set the card's **Agent URL** to a [Dogegen Companion Agent](tools/dogegen-agent/README.md) instead — see [Dogegen: same-host vs. split-host](#dogegen-same-host-vs-split-host).

**Direct-drive Dogegen (No ColourSpace)** — the Dogegen Companion Agent can also push an arbitrary RGB patch straight to Dogegen over Light Illusion's public "Resolve" pattern protocol (the same one ColourSpace uses), via its `POST /patch` endpoint. Combined with the [ArgyllCMS Direct-Meter Backend](#argyllcms-direct-meter-backend-no-paid-products), this means the app can own pattern → measure → compute → tell-user end to end with **no ColourSpace/ZRO license running at all**. This works out of the box with no extra configuration — see [Direct-drive Dogegen](tools/dogegen-agent/README.md#direct-drive-dogegen-no-colourspace) in the agent's README for how it works and the full `/patch` API.

### LightSpace Connect

When LightSpace Connect is selected, the app configures the grayscale ramp based on your tier:

- **Free tier** — up to 25 patches; supports 11-step and 21-step ramps
- **Paid tier** — unlimited patches; supports up to 51-step ramps

### AI Assistant (Optional)

Connect any OpenAI-compatible LLM endpoint (Ollama, LiteLLM, OpenAI, Claude via OpenRouter) to receive plain-English calibration coaching after each measurement import.

The assistant system has four integrated capabilities:

| Capability | What It Does |
|---|---|
| **Step guidance** | After each CSV import, the LLM receives a compact measurement summary (scalar ΔE, gamma, PQ error) and the worst-offender patches, then returns one actionable calibration step. |
| **Display memory** | Prior sessions for this TV model are injected into every prompt as a compressed history block (up to 3 sessions + baseline). The LLM can detect drift, thermal aging, and repeat known compromises. |
| **Gamut expert** | `POST /api/session/{sid}/gamut/advise` runs a deterministic gamut feasibility check per primary, then asks the LLM to explain trade-offs in plain English when a primary is outside the ADB CMS correction range. |
| **Patch strategy** | After each import the LLM also recommends which patches to add or skip next (`patch_strategy` SSE event). Strategies with confidence ≥ 0.6 are flagged for auto-apply; lower-confidence ones surface for user review. |
| **Predictive patch density** | `GET /api/session/{sid}/suggested-patches` analyzes per-patch ΔE residuals and returns an optimized patch list — denser where error is highest, sparser where results are within tolerance. Capped at a configurable budget (default 30). |
| **Delta summary** | `POST /api/report/compare/delta_summary` compares two sessions and asks the LLM to write a plain-English paragraph describing what improved, what regressed, and likely causes. |

The LLM paths (step guidance, `llm/run`, `suggested-patches`, `next-settings`) analyse only the current step's readings; pre- and post-calibration ramps are never mixed. A step with nothing measured yet returns `400` (the luminance step falls back to the pre-cal ramp).

- **Ramps:** the latest pass only, as in the report. A partial re-measure is analysed on its own; a missing white or black is taken from the luminance step or the measured black floor, and is not scored.
- **SDR luminance step:** white is judged against the configured peak, and counts as converged only within the quality gate's ±5%. The prompt carries both the reading and the target. HDR peak stays panel-limited.
- **White balance:** the latest gain and offset readings. **Color Tuner:** the latest reading of each colour; `suggested-patches` also gets these.
- **Gamma:** the latest pass, limited to the workflow's levels.
- **White balance, gamma and Color Tuner** are normalised against the luminance step's white and the measured black floor (as in the report); neither is scored as a patch.
- **Automatic insight and `llm/run`** wait until the step is complete: 1 reading for luminance, gain and offset for white balance, the gamma workflow's level count, 6 colours for Color Tuner, and at least 5 patches for ramps.

Configure under the **AI Assistant** section on the Prepare page. All AI features are non-blocking — the workflow runs fully without an LLM endpoint configured.

The **Test Connection** button on the Prepare page calls `probe_llm()` to verify that the configured endpoint is reachable and returns a valid chat response before any measurement is triggered. Errors from the LLM (HTTP errors, malformed JSON, timeouts) are logged to the server log stream and surfaced in the UI without interrupting the calibration flow.

#### Recommended Local Models (Ollama)

If you prefer to run entirely offline or want a free fallback, [Ollama](https://ollama.com) is the easiest path on Windows. All models below expose an OpenAI-compatible endpoint at `http://localhost:11434` — set the AI Assistant endpoint to that URL and pick the model name from the table.

Two of the four AI tasks (`patch_strategy`, `remediation`) require the model to return strict JSON with no surrounding text. JSON reliability is therefore the deciding factor, more so than raw reasoning quality.

| Model | VRAM | JSON reliability | Notes |
|---|---|---|---|
| **`qwen2.5:14b`** | ~9 GB | Excellent | **Top recommendation.** Best JSON discipline among 7–14B local models; already the Ollama fallback in `litellm_config.yaml`. Use this if your GPU has ≥10 GB VRAM. |
| **`qwen2.5:7b`** | ~5 GB | Very good | Best choice for 8 GB cards. Nearly as reliable as the 14B for the short prompts this app sends. |
| **`phi4:14b`** | ~9 GB | Very good | Microsoft's Phi-4; strong structured-output discipline. Comparable to Qwen 2.5 14B, slightly slower on most hardware. |
| **`llama3.1:8b`** | ~5 GB | Good | Meta's Llama 3.1 8B Instruct. Wider community support; occasional JSON fence leakage (handled by the strip logic in `llm.py`). |
| **`mistral:7b-instruct`** | ~5 GB | Good | Fast inference, lower memory pressure. Adequate for step guidance; less consistent on the patch-strategy JSON schema. |

**Quick start with Ollama:**

```bash
# Install Ollama from https://ollama.com, then:
ollama pull qwen2.5:14b
ollama serve          # starts the server on port 11434
```

In the AI Assistant section on the Prepare page, set:
- **Endpoint:** `http://localhost:11434`
- **Model:** `qwen2.5:14b` (or whichever model you pulled)

No API key is required for Ollama.

---

#### LiteLLM Proxy (Recommended)

For model-agnostic routing, response caching, and offline fallback, run the bundled LiteLLM proxy:

```bash
pip install "litellm[proxy]"
litellm --config litellm_config.yaml --port 4000
```

Then set the AI Assistant endpoint to `http://localhost:4000` and model to `tvcal-analyst`.

The proxy routes to Claude Sonnet via OpenRouter by default and falls back to a local Ollama model if the cloud provider is unavailable. Response caching avoids redundant API calls when re-running the LLM on unchanged measurements.

See `litellm_config.yaml` for available models and configuration options.

#### Direct OpenRouter (no proxy)

To route through [OpenRouter](https://openrouter.ai) without running a local
proxy, set `provider` to `openrouter` in the LLM config. The endpoint defaults
to `https://openrouter.ai/api/v1` automatically, so only `model` and `api_key`
are required:

```json
{
  "llm": {
    "provider": "openrouter",
    "model": "anthropic/claude-3-5-sonnet",
    "api_key": "sk-or-...",
    "http_referer": "https://github.com/jweber93/tv-calibration",
    "app_title": "tv-calibration"
  }
}
```

`http_referer` and `app_title` are optional, but recommended: when `provider`
is `openrouter`, requests carry two OpenRouter-specific headers built from them:
`HTTP-Referer` (per-app rate-limit attribution; sent only when `http_referer`
is set) and `X-Title` (display name shown in OpenRouter's usage dashboard,
defaults to `tv-calibration`). The **Test Connection** probe sends the same
headers as real calls, so a passing probe reflects a working configuration.

### ADB TV Control

For supported TVs, the app can apply color management settings directly over Android Debug Bridge without navigating service menus:

- Push CMS values (hue, saturation, brightness per channel) to the TV's DEX interface
- Read and set picture mode, brightness, contrast, and saturation
- Deploy adjustments from the Color Tuner step with a single button click

ADB must be installed and your TV must have ADB debugging enabled over the network. The ADB status card appears on measurement steps when a compatible device is detected.

### Autocal (Guided CMS Loop)

A Calman-style closed loop that automates Color Tuner convergence: measure → compute the correction → apply it → re-measure, iterating per primary until each is within tolerance (ΔE < 3.0) or the iteration cap is hit.

- **Manual apply** (works on every TV): the loop tells you exactly which CMS control to change and by how much; you make the change on the TV, click **"I made the change — Remeasure"**, and the loop re-measures.
- **Auto apply** (ADB-capable TVs): the loop pushes the correction directly via ADB with read-back verification. If an ADB write or read-back fails for a given step, that one step falls back to a manual instruction (same confirm-and-remeasure flow) instead of aborting the run.
- The correction step is a damped, oscillation-safe controller (`calibrator/autocal.py`) — not a raw proportional gain — so it converges instead of hunting back and forth across the target.
- `skip_stalled_controls` (opt-in): once a control saturates at its ±10 boundary without resolving its error, stop spending iterations on it so the remaining controls converge faster.
- Whenever a step needs the user to act (manual mode, or an ADB fallback), the loop pauses — re-measuring before the change is actually made would just report a stale reading — and resumes as soon as the step is confirmed.

The Color Tuner step's **Autocal** card runs this end-to-end in the UI: pick apply mode and iteration cap, hit **Start Autocal**, and watch each primary's live ΔE and status (`Measuring… / Waiting on you / Converged / Keep going`). **Stop** cancels cooperatively — a paused run also unblocks on Stop.

**API:**

```
POST /api/session/{sid}/autocal/run      { colours?, apply_mode?, damping?, max_iterations?,
                                            skip_stalled_controls?, bridge_timeout?,
                                            bridge_poll_interval?, device? }
POST /api/session/{sid}/autocal/stop
POST /api/session/{sid}/autocal/confirm  → unblocks a run paused on a manual (or ADB-fallback)
                                            step once the user has made the change on the TV
GET  /api/session/{sid}/autocal/history  → full per-primary iteration history for the most recently
                                            completed run (error, ΔE, damping, gain source, oscillation/
                                            stall flags, whether the step required user action) —
                                            useful for tuning damping or diagnosing why a loop
                                            converged, stalled, or oscillated
GET  /api/session/{sid}/autocal/stream   → SSE: autocal_start, autocal_iteration, autocal_waiting,
                                            autocal_colour_done, autocal_done, autocal_error
```

`autocal_waiting` fires (with `{colour, iteration}`) whenever the loop is paused on `/autocal/confirm`; `autocal_iteration` payloads include `delta_e` (the ΔE from that iteration's measurement) and `requires_user_action` (whether that step's apply was manual/fell back to manual).

`apply_mode`, `damping`, `max_iterations`, `skip_stalled_controls`, `bridge_timeout` (seconds, how long to wait for a triggered measurement to land before giving up), and `bridge_poll_interval` (seconds, how often to check) all default to the values saved in `.prefs.json` (`autocal.*`) when omitted from the request; set them via `POST /api/prefs` with `autocal_apply_mode` / `autocal_damping` / `autocal_max_iterations` / `autocal_skip_stalled_controls` / `autocal_bridge_timeout` / `autocal_bridge_poll_interval`.

### Server Logs Panel

A live server log stream is available in the UI for debugging. The panel tails the FastAPI process log in real time via `GET /api/logs/stream` (SSE). Log entries include CSV import events, LLM trigger attempts, Dogegen process lifecycle, and any server-side errors. The panel is collapsed by default; expand it from the header bar.

### Before/After Delta Report

Compare any two calibration sessions side-by-side to quantify the impact of adjustments over time — useful for comparing SDR vs. HDR10, pre-treatment vs. post-treatment, or any two arbitrary sessions.

**API:**

```
GET  /api/report/compare?a={session_id}&b={session_id}           → JSON delta payload
GET  /api/report/compare?a={session_id}&b={session_id}&format=html → side-by-side HTML
GET  /api/report/compare?a={session_id}&b={session_id}&format=pdf  → printable PDF
POST /api/report/compare/delta_summary?a={id}&b={id}             → LLM prose paragraph
```

The delta payload includes per-metric differences (Δ Pre-Cal ΔE, Δ Post-Cal ΔE, Δ WB ΔE, Δ CMS ΔE, Δ Gamma, Δ Improvement %, Δ Peak Luminance) plus a `tv_mismatch` and `mode_mismatch` flag when sessions aren't directly comparable.

The optional LLM delta summary endpoint asks the configured AI assistant to write a plain-English paragraph explaining what improved, what regressed, and why.

**CLI:**

```bash
python cli.py compare session_a.json session_b.json
python cli.py compare session_a.json session_b.json \
  --llm-endpoint http://localhost:4000 --llm-model tvcal-analyst
```

Accepts either saved session JSON files or history-entry JSON files from `.calibration-history/`.

### Predictive Patch Density

Instead of a fixed measurement grid, the AI assistant can analyze current ΔE and gamma residuals and recommend a custom next-round patch set: denser sampling where error is highest, sparser where results are already within tolerance.

**API:**

```
GET  /api/session/{sid}/suggested-patches?budget=30
POST /api/session/{sid}/suggested-patches/run
```

`GET suggested-patches` returns a `PatchOptimization` object:

```json
{
  "patches": [
    {
      "nits": 80.0, "r": 200, "g": 200, "b": 200,
      "priority": "high",
      "label": "Gray 78%",
      "rationale": "ΔE 4.2 at this stimulus — add finer interpolation steps"
    }
  ],
  "rationale": "Dense sampling added in 60–85% range where gamma deviates > 0.15",
  "confidence": 0.82,
  "auto_apply": true,
  "patch_count": 12
}
```

Patches with `auto_apply: true` (confidence ≥ 0.7) can be forwarded directly to the ZRO Bridge via `POST suggested-patches/run`, which sends them to `{bridge_url}/measure/sequence` for immediate measurement. They go in batches of 5, each allowed 25 s per patch. If a later batch fails, the response keeps the earlier results with `complete: false` and an `error` message; a timeout with nothing measured returns 504. XYZ readings (argyll backend) are saved in the session file as `sequence_readings` but not analysed, because the requested patch is not yet put on screen.

The patch count is capped by the `budget` query parameter (default 30, maximum 200).

### PDF and HTML Reports

The Report page offers three export formats:

- **Download PDF** — a paginated PDF with stat cards, measurement tables, and session metadata. Generated server-side via WeasyPrint.
- **Open Full HTML Report** — the same content as an interactive browser page, suitable for sharing or archiving.
- **Download JSON** — the raw report data for use in external tools or scripts.

---

## TV Profiles

TV profiles define the recommended picture mode, reset values, service menu paths, and control ranges for a specific TV model. The app ships with profiles for:

| TV | Modes |
|---|---|
| Hisense U8G | SDR, HDR10, Dolby Vision |
| TCL 6-Series (7105X) | SDR, HDR10 |
| LG OLED55B7A (B7, 2017) | SDR, HDR10, Dolby Vision |
| Vizio V-Series (V4K55M) | SDR, HDR10 |

**Adding a profile** — profiles are defined in `calibrator/profiles.py`. Each profile is a Python dataclass specifying the TV name, supported modes, picture mode name, menu navigation paths, and a list of settings to reset, disable, and configure before calibration.

If your TV isn't listed, you can still use the app by creating a session with any TV name — the guidance steps will still run; only the TV-specific checklist content will be absent.

---

## Measurement Settings

| Setting | Options | Notes |
|---|---|---|
| **Grayscale Ramp** | 11-step, 21-step, 51-step | 51-step requires LightSpace Connect paid tier |
| **Signal Range** | Auto, Full (0–255 / 0–1023), Limited (16–235 / 64–940) | Auto snaps each code value to the nearest 5% stimulus level and infers the range; override if the auto-detection is wrong |
| **Patch Code Scale** | 8-bit, 10-bit | Use 10-bit for Dogegen HDR10 workflows |

These are configured on the Prepare page and persist for the session. The Measurement Settings section collapses to show a one-line summary (e.g., *21-step · Full Range · 10-bit*) after setup.

---

## Command-Line Interface

For batch analysis without the web UI:

```bash
python cli.py --csv /path/to/measurements.csv
```

Options:

| Flag | Description |
|---|---|
| `--mode sdr\|hdr` | Calibration mode |
| `--eotf pq\|gamma22\|bt1886\|<value>` | Target EOTF |
| `--target-space bt709\|p3d65\|bt2020` | Target color gamut |
| `--watch` | Watch for new CSV files and re-analyze on change |

### Comparing Sessions (CLI)

Compare two saved session or report JSON files from the command line:

```bash
python cli.py compare before.json after.json
python cli.py compare before.json after.json \
  --llm-endpoint http://localhost:4000 --llm-model tvcal-analyst
```

Accepts session report JSON files (exported via `GET /api/session/{sid}/report`) or `.calibration-history/{tv_key}/sessions.jsonl` entries. When an LLM endpoint is configured, appends a plain-English analysis paragraph below the delta table.

---

## Project Structure

```
calibrator/
  session.py          Session state machine and step logic
  profiles.py         TV model profile definitions (including LLM schema per model)
  guidance.py         Adjustment computation (WB, gamma, CMS)
  history.py          Per-display calibration history store (sessions.jsonl)
  quality.py          Quality gate thresholds and evaluation
  zro_import.py       ColourSpace ZRO CSV parser and classifier
  csv_adapter.py      Generic CSV → session bucket mapper (grayscale vs. color)
  file_watcher.py     Watch folder / auto-import
  adb_control.py      Android Debug Bridge integration
  reports.py          HTML and PDF report rendering
  models.py           Report dataclasses
  utils.py            Stimulus % conversion, ΔE helpers, rating labels
  runtime.py          Startup dependency checks and Rich console instance

calcore/
  models.py           Measurement, CalibrationTarget, Patch dataclasses
  analysis.py         ΔE 2000, gamma, PQ EOTF calculations
  colour.py           CIE conversions, CCT, primary chromaticities
  spaces.py           RGB↔XYZ matrices and primary chromaticities (BT.709, P3-D65, BT.2020)
  targets.py          Target XYZ computation per patch (grayscale + color primaries)
  csv_import.py       Generic ColourSpace CSV parser (header and headerless formats)
  gamut.py            Per-primary gamut feasibility check (PrimaryConstraint, GamutDiagnosis)
  patch_planner.py    Predictive patch density planning (SuggestedPatch, PatchOptimization)
  phase.py            Calibration phase determination logic
  llm.py              LLM client — guidance, history injection, patch strategy, remediation,
                      delta summary, patch optimization

server.py             FastAPI application (REST + SSE)
cli.py                Command-line batch analysis entry point
litellm_config.yaml   LiteLLM proxy config (model routing, caching, offline fallback)
Dockerfile            Container image for calcore-server (Python 3.12 + WeasyPrint)
docker-compose.yml    Composed stack: calcore-server + LiteLLM proxy + Samba share
unraid-template.xml   Unraid Community Applications container template
frontend/             React + Vite source (built output in static/)
static/               Pre-built frontend assets served by FastAPI
tests/                API, unit, and integration tests
tools/                Reference CSV sequences for ZRO workflows

.prefs/.prefs.json    Persisted user preferences — watch path, LLM endpoint, Dogegen
                      config, ZRO bridge URL, autocal apply mode/damping/iteration
                      cap. Auto-created; gitignored. Written atomically on every
                      UI change; loaded at server startup. Lives inside its own
                      .prefs/ directory so Docker/Unraid bind-mount the directory
                      rather than the file itself (mounting a single file that
                      doesn't exist yet makes Docker create a directory in its
                      place instead).

.calibration-history/ Per-TV session history (auto-created; gitignored)
  {tv_key}/
    sessions.jsonl    One JSON line per completed calibration
    baseline.json     First-ever calibration reference
```

---

## Development

### Running the Frontend Dev Server

```bash
cd frontend
npm install
npm run dev
```

The Vite dev server proxies API requests to `http://localhost:8000` and hot-reloads on file changes.

### Building the Frontend

```bash
cd frontend
npm run build
```

Output goes to `static/`, which the FastAPI server serves directly.

### Running Tests

```bash
pytest -q
```

Targeted test runs:

```bash
pytest -q tests/test_calcore        # Color math unit tests
pytest -q tests/test_server_api.py  # API integration tests
python -m compileall calcore calibrator server.py cli.py
python3 scripts/generate_sample_report_artifacts.py
cd frontend && npm run test:report-visual
```

The report visual regression check generates a deterministic sample calibration
report as HTML and PDF, then uses Playwright screenshot diffing against the
committed baseline in `frontend/tests/snapshots/report/` to catch layout drift.

---

## AI Integration Architecture

The AI system is structured as three tiers:

```
┌─────────────────────────────────────────────────────────┐
│                  tv-calibration server                  │
│                                                         │
│  CSV import (manual, watch-folder, or generic CSV)      │
│    → _calcore_analyze() → Summary                       │
│                    │                                    │
│                    ├─ scalar metrics (ΔE, gamma, PQ)    │
│                    ├─ top_offenders (worst 3 patches)   │  ← P0: prompt
│                    └─ PRE-COMPUTED guidance context     │     leakiness fix
│                                                         │
│  profiles.py → llm_schema (per TV model)                │  ← TV-specific
│    injected into prompt as control-range context        │     nomenclature
│                                                         │
│  calibrator/history.py                                  │
│    load_history(tv_key) → compressed history block      │  ← P1/P2: display
│                    │                                    │     memory
│                    ▼                                    │
│  calcore/llm.py                                         │
│    call_llm(summary, cfg, phase,                        │
│             history_block=...)        → step guidance   │  ← SSE: llm_insight
│    query_next_patch_strategy(...)     → patch sequence  │  ← SSE: patch_strategy
│    query_gamut_advice(diagnosis_text) → trade-off prose │  ← POST gamut/advise
│    query_remediation(event_type, ...) → recovery steps  │  ← POST hw/remediate
│                                                         │
│  calcore/gamut.py                                       │
│    assess_gamut_constraints(color_rows) → GamutDiagnosis│  ← P3: expert-in-loop
│    format_gamut_diagnosis() → text for LLM              │
└─────────────────────────────────────────────────────────┘
              │
              ▼ HTTP POST /v1/chat/completions
┌─────────────────────────────────────────────────────────┐
│           LiteLLM proxy  (localhost:4000)               │
│                                                         │
│  • Response cache (TTL 1h) — avoids duplicate API calls │
│  • Routes: OpenRouter → Claude / GPT-4o / local Ollama  │
│  • Fallback: cloud → local Ollama on network failure    │
└─────────────────────────────────────────────────────────┘
              │
              ▼
    Upstream model (Claude Sonnet / GPT-4o / Qwen local)
```

### AI Data Flow: What Gets Sent to the LLM

The LLM prompt contains **only pre-aggregated data** — no raw per-patch XYZ arrays:

| Data sent | Source | Why |
|---|---|---|
| `grayscale_avg_de`, `grayscale_max_de`, `grayscale_over_3` | Summary scalars | Trend judgment |
| `gamma_midtones`, `pq_err_midtones` | Summary scalars | EOTF diagnosis |
| `color_75/100_avg_de`, `color_75/100_chroma_avg` | Summary scalars | Gamut diagnosis |
| `top_offenders` (worst 3 patches, label + ΔE only) | Derived from rows | Actionable specifics |
| `DISPLAY HISTORY` block | `.calibration-history/` | Drift / aging context |
| `llm_schema` (control paths, ranges, menu terminology) | `profiles.py` per TV model | TV-specific adjustment guidance |
| Phase, mode, EOTF, target space | Session config | Framing |

**Not sent:** full `grayscale_rows`, full `color_rows` (raw XYZ triples). These exist in the `Summary` for UI rendering but are excluded from the LLM payload.

### API Endpoints Reference

| Method | Endpoint | Purpose |
|---|---|---|
| `GET` | `/api/session/{sid}/gamut/diagnosis` | Per-primary gamut constraint report (deterministic) |
| `POST` | `/api/session/{sid}/gamut/advise` | LLM trade-off advice for out-of-range primaries |
| `GET` | `/api/session/{sid}/history` | Calibration history for this TV model |
| `POST` | `/api/session/{sid}/hardware/remediate` | LLM-guided hardware fault recovery plan |
| `POST` | `/api/session/{sid}/import/generic` | Import any CSV (header or headerless; grayscale or color) |
| `GET` | `/api/prefs` | Read persisted user preferences |
| `POST` | `/api/prefs` | Write user preferences (watch path, LLM config, Dogegen, bridge URL) |
| `GET` | `/api/logs/stream` | SSE stream of server log lines (for the in-UI logs panel) |
| `GET` | `/api/report/compare?a={id}&b={id}` | JSON delta payload comparing two sessions |
| `GET` | `/api/report/compare?a={id}&b={id}&format=html` | Side-by-side HTML comparison report |
| `GET` | `/api/report/compare?a={id}&b={id}&format=pdf` | Printable PDF comparison report |
| `POST` | `/api/report/compare/delta_summary?a={id}&b={id}` | LLM-authored plain-English delta summary |
| `GET` | `/api/session/{sid}/suggested-patches?budget=30` | LLM-optimized patch list from residual analysis |
| `POST` | `/api/session/{sid}/suggested-patches/run` | Forward suggested patches to the ZRO Bridge |
| `POST` | `/api/session/{sid}/autocal/run` | Start the guided CMS autocal loop (measure → correct → apply → re-measure) |
| `POST` | `/api/session/{sid}/autocal/stop` | Cooperatively cancel a running autocal loop |
| `GET` | `/api/session/{sid}/autocal/history` | Full per-primary iteration history for the most recently completed autocal run |
| `GET` | `/api/session/{sid}/autocal/stream` | SSE stream of per-iteration autocal progress |

SSE stream (`GET /api/session/{sid}/llm/stream`) now emits two event types:

| Event | Description |
|---|---|
| `llm_insight` | One-step calibration guidance (existing) |
| `patch_strategy` | Recommended patch additions/skips for next pass; `auto_apply: true` if confidence ≥ 0.6 |

---

## Glossary

| Term | Meaning |
|---|---|
| **ΔE (Delta E)** | Perceptual color difference. ΔE < 2 is invisible to most viewers; < 1 is considered excellent. |
| **CCT** | Correlated Color Temperature in Kelvin. The D65 standard white point is 6504 K. |
| **EOTF** | Electro-Optical Transfer Function — the curve that maps signal values to screen brightness. BT.1886 targets γ ≈ 2.40; PQ is used for HDR10. |
| **Grayscale Ramp** | A sweep of gray patches from 0% to 100% stimulus, used to evaluate gamma and white point tracking. |
| **Signal Range** | Whether patch codes use the full 0–255 (or 0–1023) range or the limited 16–235 (64–940) video range. |
| **CMS / Color Tuner** | Color Management System — per-primary adjustments for hue, saturation, and luminance of the six color primaries and secondaries. |
| **ZRO** | ColourSpace ZRO / Zero — the measurement software by LightIllusion that drives colorimeters and exports CSV data. |
| **Dogegen** | A Windows pattern generator application that sends HDR10 test patches over HDMI. |
| **LightSpace Connect** | An Apple TV app that pairs with ColourSpace to generate patches via an Apple TV connected to the display. |
| **ArgyllCMS / `spotread`** | Free, open-source color management tools; `spotread` takes single-shot meter readings directly, letting the Bridge measure without ColourSpace/ZRO. |
| **CCMX/CCSS** | ArgyllCMS meter-correction file formats — a per-meter, per-panel spectral correction colorimeters need for accurate readings on wide-gamut panels. |
