<a id="readme-top"></a>

<div align="center">

<img src="frontend/public/icon.png" alt="tv-calibration icon: a purple and blue angular bolt" width="96">

# tv-calibration

**Step-by-step TV calibration from your ColourSpace ZRO measurements.**

[![MIT License](https://img.shields.io/badge/license-MIT-7c3aed?style=flat-square)](LICENSE) [![CI](https://github.com/jweber93/tv-calibration/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/jweber93/tv-calibration/actions/workflows/ci.yml) [![Python 3.11 to 3.13](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-7c3aed?style=flat-square)](.github/workflows/ci.yml)

[Installation](#installation) &nbsp;•&nbsp; [Quick Start](#quick-start) &nbsp;•&nbsp; [What It Does](#what-it-does) &nbsp;•&nbsp; [Workflow](#calibration-workflow) &nbsp;•&nbsp; [Documentation](#documentation)

</div>

A self-hosted web app that walks you through an SDR, HDR10 or Dolby Vision calibration. It imports each CSV that ColourSpace ZRO exports, scores it against the target, and tells you which TV control to move and in which direction. It ends with a before/after report.

```mermaid
%%{init: {'theme': 'base', 'themeVariables': {'primaryColor': '#f3e8ff', 'primaryBorderColor': '#7c3aed', 'primaryTextColor': '#1f1235', 'lineColor': '#8b5cf6', 'edgeLabelBackground': '#f3e8ff', 'clusterBkg': 'transparent', 'clusterBorder': '#8b5cf6', 'titleColor': '#8b5cf6'}}}%%
flowchart LR
    G["Pattern generator<br/>Dogegen or LightSpace Connect"] -->|HDMI| TV["Your TV"]
    TV -->|light| Z["Meter +<br/>ColourSpace ZRO"]
    Z -->|CSV export| A["tv-calibration"]
    A -->|"control + direction"| TV
    A --> R["Report<br/>HTML, PDF, JSON"]
```

## Requirements

| Need | Details |
| --- | --- |
| Python | 3.11, 3.12 or 3.13 (the versions CI tests), or Docker |
| Measurement software | [ColourSpace ZRO or Zero](https://www.lightillusion.com/), exporting CSV |
| Meter | A colorimeter or spectrophotometer that works with ColourSpace |
| Pattern generator | **Dogegen** on a Windows PC, or **LightSpace Connect** on an Apple TV |

> [!IMPORTANT]
> The guided workflow needs measurements in CSV form. The bundled ArgyllCMS backend can read a meter without ColourSpace, but only [Color Tuner readings are saved](docs/measurement-hardware.md#argyllcms-backend).

## Installation

```bash
git clone https://github.com/jweber93/tv-calibration.git
cd tv-calibration
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
uvicorn server:app --port 8000
```

Open <http://localhost:8000>. The web UI is prebuilt, so Node.js is only needed for frontend development.

> [!WARNING]
> The server has no login. Add `--host 0.0.0.0` only on a network you trust.

PDF export also needs WeasyPrint's native libraries; the [Dockerfile](Dockerfile) lists the Debian packages. HTML and JSON reports work without them.

<details>
<summary><b>Run it in Docker instead</b></summary>

The published image includes the PDF libraries. These mounts keep your sessions, history and preferences when the container is replaced:

```bash
docker run -d --name tv-cal \
  -p 8000:8000 \
  -v tv-cal-sessions:/app/.sessions \
  -v tv-cal-history:/app/.calibration-history \
  -v tv-cal-prefs:/app/.prefs \
  -v /path/to/zro-drops:/data/zro-drops \
  -e WATCH_ROOT=/data/zro-drops \
  ghcr.io/jweber93/tv-calibration:latest
```

Replace `/path/to/zro-drops` with the folder ColourSpace exports to. See [Docker](docs/docker.md) for Compose, Unraid and split-host setups.

</details>

## Configuration

Nothing is required for a first run. These environment variables cover the common cases:

| Variable | Default | Purpose |
| --- | --- | --- |
| `WATCH_ROOT` | your home directory | The watch folder must be inside this path |
| `ZRO_BRIDGE_URL` | `http://localhost:7070` | [ZRO Bridge](docs/measurement-hardware.md#zro-bridge), for the **Measure** button |
| `DOGEGEN_PATH` | empty | Dogegen executable on the same machine as the server |
| `DOGEGEN_AGENT_URL` | empty | [Dogegen agent](docs/measurement-hardware.md#dogegen) on another PC; overrides `DOGEGEN_PATH` |
| `TVCAL_HISTORY_DIR` | `.calibration-history` | Where per-TV history is stored |

Bridge and Dogegen settings can also be changed in the app. Saved values in `.prefs/.prefs.json` override the environment variables. The [AI assistant](docs/ai-assistant.md) is set up only in the app.

## Quick Start

1. **Pick your TV and signal mode**, then choose **Begin Calibration**.
2. **Work through Prepare TV.** Select your pattern generator, then follow the checklist of settings to reset, disable and configure.
3. **Start Auto-Watch.** In the side panel, enter the folder ColourSpace exports to and choose **Watch**. You can also drop a CSV on the panel.
4. **Measure the patches each step asks for.** New CSVs are imported a few seconds after ColourSpace finishes writing them.
5. **Make the suggested change, then re-measure** until the step's quality gate passes.
6. **Finish at Report** and save the results as PDF, HTML or JSON. Sessions are deleted after 7 days without changes.

ColourSpace patch lists for HDR10 are in [`tools/reference/`](tools/reference/).

## What It Does

- 📥 **Automatic import**: watches a folder or a single CSV, and recovers if a network share drops out.
- 🎯 **Specific guidance**: turns white balance, gamma and color errors into moves on your TV's own controls.
- ✅ **Quality gates**: shows whether each adjustment is within tolerance before you move on.
- 🔁 **Autocal**: repeats measure, correct and re-measure for each primary color. [More](docs/autocal.md)
- 📊 **Before/after reports**: exports one session, or compares any two.
- 🤖 **Optional AI coaching**: works with any OpenAI-compatible endpoint, local or hosted. [More](docs/ai-assistant.md)

## Calibration Workflow

| Step | What you do | Gate |
| --- | --- | --- |
| Mode | Choose SDR, HDR10 or Dolby Vision | |
| Prepare TV | Set the picture mode and work through the checklist | |
| Pre-Cal Grayscale | Measure a baseline ramp | Every ramp level measured |
| Luminance | Set black level, clipping and peak brightness | SDR: within 5% of target. HDR: plausible peak |
| White Balance | Adjust gain at 80% gray and offset at 30% | ΔE below 1.5 on both |
| Gamma | Measure 4 levels, or 19 with the U8G's fine workflow | SDR: within 0.05 of target gamma |
| Color Tuner | Adjust red, green, blue, cyan, magenta and yellow | ΔE below 3.0 on all six |
| Post-Cal Grayscale | Repeat the ramp to verify | Every ramp level measured |
| Report | Review and export | |

The sidebar also lists **Patch Optimizer** before Report. It is optional and needs an AI model: the workflow goes straight to Report, and you can go back to it from there.

Completed steps stay clickable, so you can go back. Color Tuner can be skipped if you have not measured any colors.

## Supported TVs

Each profile supplies picture modes, menu paths, reset values and control names for SDR, HDR10 and Dolby Vision.

| TV | Adjustments |
| --- | --- |
| Hisense U8G | Manual, or automatic color tuning [over ADB](docs/autocal.md#automatic-apply-over-adb) |
| TCL 7105X | Manual |
| LG OLED55B7A | Manual |
| Vizio V4K55M-0801 | Manual |

A TV needs a profile before you can select it. To add one, write a `_build_<model>_profile()` function in [`calibrator/profiles.py`](calibrator/profiles.py) and register it in `TV_PROFILES`.

## Documentation

| Page | Covers |
| --- | --- |
| [Docker](docs/docker.md) | Standalone container, Compose, Unraid, split-host setup and troubleshooting |
| [Measurement hardware](docs/measurement-hardware.md) | ZRO Bridge, ArgyllCMS, Dogegen, LightSpace Connect, signal settings |
| [Autocal](docs/autocal.md) | The guided color loop, tuning options and ADB control |
| [AI assistant](docs/ai-assistant.md) | Endpoints, LiteLLM, Ollama and what is sent to the model |
| [CLI and API](docs/cli-and-api.md) | Command-line analysis, session comparison and HTTP endpoints |
| [Windows Companion](tools/windows-companion-tools/README.md) | One executable for the ZRO Bridge and Dogegen agent |

<a id="full-split-host-math--ui-in-docker-spectrometer--dogegen-on-a-windows-pc"></a>
<a id="dogegen-same-host-vs-split-host"></a>

**Server on one machine, meter and Dogegen on a Windows PC?** See [Full Split-Host](docs/docker.md#full-split-host).

## Architecture

```mermaid
%%{init: {'theme': 'base', 'themeVariables': {'primaryColor': '#f3e8ff', 'primaryBorderColor': '#7c3aed', 'primaryTextColor': '#1f1235', 'lineColor': '#8b5cf6', 'edgeLabelBackground': '#f3e8ff', 'clusterBkg': 'transparent', 'clusterBorder': '#8b5cf6', 'titleColor': '#8b5cf6'}}}%%
flowchart LR
    UI["React UI<br/>frontend/"] <-->|REST + SSE| S["FastAPI<br/>server.py"]
    S --> B["Sessions, guidance, reports<br/>calibrator/"]
    B --> C["Color science<br/>calcore/"]
    S --> C
    S -->|HTTP| W["Windows services<br/>ZRO Bridge, Dogegen agent"]
    S -.->|optional| L["LLM endpoint"]
    S -.->|optional| D["Hisense U8G<br/>over ADB"]
```

<details>
<summary><b>Repository layout</b></summary>

```text
server.py             FastAPI app: REST, SSE and the web UI
cli.py                Command-line analysis and session comparison
calcore/              Color science and analysis; no hardware or web imports
calibrator/           Sessions, guidance, TV profiles, imports, autocal, reports
frontend/             React + Vite source
static/               Built frontend, served by server.py
tools/                Windows services and ColourSpace patch lists
tests/                Backend tests, including golden regression data
litellm_config.yaml   Optional LiteLLM proxy configuration
unraid-template.xml   Unraid container template
```

Created at runtime and ignored by Git:

```text
.sessions/                       One JSON file per session
.prefs/.prefs.json               Saved preferences
.calibration-history/{tv_key}/   sessions.jsonl and baseline.json
```

A session file is deleted 7 days after its last change. Calibration history is kept.

</details>

<details>
<summary><b>Glossary</b></summary>

| Term | Meaning |
| --- | --- |
| ΔE | Perceptual color difference, computed here as CIEDE2000. Lower is better. |
| D65 | The white point target: x 0.3127, y 0.3290. |
| EOTF | The curve from signal level to screen brightness. SDR uses BT.1886; HDR10 and Dolby Vision use PQ (ST.2084). |
| Grayscale ramp | Gray patches from 0% to 100% stimulus. |
| Signal range | Full (0–255, or 0–1023 in 10-bit) or limited (16–235, or 64–940). |
| CMS | Color management system: hue, saturation and brightness controls per color. Called Color Tuner in the app. |
| CCMX/CCSS | ArgyllCMS correction files that help a colorimeter read a particular panel type accurately. |

</details>

## Testing

```bash
pytest -m "not hardware" -n auto --dist worksteal
```

Frontend checks run from `frontend/`:

```bash
npm ci
npm run lint
npm run test:unit
npm run build
```

`npm run dev` starts Vite on port 5173 and proxies API calls to port 8000. `npm run build` writes to `static/`; commit that output with any frontend change, because CI rejects a stale bundle.

## Contributing

Contributions are welcome, and you don't need a TV or a meter for most of them. [CONTRIBUTING.md](CONTRIBUTING.md) covers setup, tests, adding a TV and pull requests. Report security problems [privately](SECURITY.md). Changes are recorded in the [changelog](CHANGELOG.md).

## License

[MIT](LICENSE)

**AI training:** The author asks that this repository not be used to train machine learning models. This is a request, not a modification of the MIT License.

<div align="center">

<a href="#readme-top">↑ Back to top</a>

</div>
