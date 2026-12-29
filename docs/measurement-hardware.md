# Measurement Hardware

How the app connects to meters and pattern generators, and which signal settings to match.

| Section | Covers |
| --- | --- |
| [CSV Import](#csv-import) | The path every measurement takes into a session |
| [ZRO Bridge](#zro-bridge) | Triggering ColourSpace from the app |
| [ArgyllCMS Backend](#argyllcms-backend) | Reading a meter directly, and its current limits |
| [Dogegen](#dogegen) | HDR10 and SDR patterns from a Windows PC |
| [LightSpace Connect](#lightspace-connect) | Patterns from an Apple TV |
| [Measurement Settings](#measurement-settings) | Ramp size, signal range and bit depth |

## CSV Import

Set ColourSpace to export CSV files to a folder the server can read, then enter that folder, or one CSV file, under **Auto-Watch**. The path must be inside `WATCH_ROOT`, which defaults to your home directory.

The server waits 2.5 seconds after the last write before importing. If the folder disappears, the panel shows an error; watching resumes when it returns, including files written in the meantime.

You can also drop a file on the side panel. `POST /api/session/{sid}/import/generic` accepts other CSVs with RGB code values and either xyY or XYZ readings.

## ZRO Bridge

The bridge is a small HTTP service for the Windows PC running ColourSpace. It makes the app's **Measure** button work. Without it, start measurements in ColourSpace yourself; importing still works.

Set `backend` in `bridge.json`:

| Backend | What it does | Status |
| --- | --- | --- |
| `pyautogui` (default) | Focuses the ColourSpace window and sends a key press or click | Works with the guided workflow |
| `argyll` | Reads the meter with ArgyllCMS `spotread` | Only Color Tuner readings are saved; see below |
| `remote_control` | Light Illusion Remote Control protocol | Experimental stub; measuring always fails |

Installation, configuration and the bridge API are in the [ZRO Bridge README](../tools/zro-bridge/README.md).

## ArgyllCMS Backend

With `"backend": "argyll"`, the bridge runs `spotread` and returns an absolute XYZ reading without ColourSpace.

> [!IMPORTANT]
> This does not replace ColourSpace for the whole guided workflow yet. In the **Color Tuner** step, **Measure** and Autocal save the reading, with no CSV import. Display the colour patch yourself first: the app identifies it from the reading's hue and rejects one that looks like white. Autocal pauses and asks for the right patch when the reading looks like a different colour. It cannot tell saturation or brightness levels apart, so show the Color Tuner patch for that colour. Grayscale, luminance, white balance and gamma readings are not saved; import a CSV for those steps. Readings from a suggested-patch run are saved as `sequence_readings` but not analyzed.

To set it up:

1. Install [ArgyllCMS](https://www.argyllcms.com/). Put `spotread` on `PATH`, or set `argyll_spotread_path` to its full path. Linux meters also need the udev rules that ship with ArgyllCMS.
2. Set `"backend": "argyll"` in `bridge.json`.
3. Choose the meter in the ArgyllCMS card in the app's side panel. The app saves the choice and sends it to the bridge.

| Setting in `bridge.json` | Default | Purpose |
| --- | --- | --- |
| `argyll_spotread_path` | `spotread` | Name or full path of the executable |
| `argyll_port` | `null` | Meter to use; `null` lets `spotread` choose |
| `argyll_timeout_s` | `20.0` | Time limit for one reading |
| `argyll_correction` | `null` | CCMX or CCSS correction file |
| `argyll_refresh_mode` | `null` | `refresh` for PWM or CRT-like panels, `non_refresh` for steady ones |
| `argyll_refresh_rate_hz` | `null` | Known refresh or PWM frequency, if detection is unreliable |
| `argyll_integration_mode` | `null` | `non_adaptive` is faster but can be less accurate in dark patches; `averaging` works on meters that support it |

Colorimeters need a correction file for accurate readings on wide-gamut panels; spectrophotometers do not. If `spotread` reports a missing correction, the reading includes a `warning`.

Leave the last three settings at `null` unless readings are noisy on a flickering panel. They need ArgyllCMS 3 or later; older versions return `spotread_error`.

## Dogegen

Dogegen generates patterns on a Windows PC over HDMI. Select it on the Prepare page.

| Where the server runs | Set |
| --- | --- |
| Same Windows PC as Dogegen | `DOGEGEN_PATH`, or the executable path in the Dogegen card |
| Anywhere else | `DOGEGEN_AGENT_URL`, or **Agent URL** in the card, pointing to the [Dogegen agent](../tools/dogegen-agent/README.md) |

The app starts Dogegen when you choose **Start** in the card, or when you choose **Measure** and it is not running. For HDR10 it launches with a 10% window and MaxCLL 1000 by default. Change those in the card or with `DOGEGEN_WINDOW_PCT` and `DOGEGEN_MAXCLL`; for a remote agent, edit its `agent.json`. To drive Dogegen from ColourSpace, first open **Hardware Options → Network Server** in ColourSpace and choose **Connect**. Dogegen connects to it once, at launch, and does not retry.

Recommended HDR10 path: ST2084 Rec.2020, 10 bpc, RGB 4:4:4 Full, a 10% window on black, Full range and the 21-step ramp.

> [!IMPORTANT]
> When the Dogegen agent and ColourSpace run on the same PC, both use port 20002 by default. If the agent gets it, ColourSpace cannot control Dogegen. Set `resolve_host` in `agent.json` to the ColourSpace host (`127.0.0.1` on the same PC) and restart the agent: the agent then points Dogegen at ColourSpace and does not start its own Resolve listener at all, leaving port 20002 free (#840).

The agent can also display a single RGB patch without ColourSpace, through its [`POST /patch`](../tools/dogegen-agent/README.md#post-patch) endpoint. The app does not call that endpoint yet.

## LightSpace Connect

[LightSpace Connect](https://lightillusion.com/lightspace_connect.html), developed by Caplaz, shows patterns on an Apple TV. For SDR, the app connects to ColourSpace's **Network Server** and ColourSpace sends each patch. For HDR, the app generates a patch video that you play in sync with ColourSpace's DIP Mode; the video generator is a separate in-app purchase. The tier you select in the app decides which ramps are available:

| Tier | Patch limit | Ramps |
| --- | --- | --- |
| Free | 25 | 11 or 21 steps |
| Paid | None | 11, 21 or 51 steps |

## Measurement Settings

Set these on the Prepare page. A wrong signal range shifts every stimulus level and skews gamma.

| Setting | Options | Typical choice |
| --- | --- | --- |
| Grayscale Ramp | 11 or 21 steps; 51 with LightSpace Connect's paid tier | 21 steps for Dogegen HDR10 |
| Signal Range | Full or limited | Full for a PC with Dogegen; often limited for Apple TV |
| Patch Code Scale | 8-bit, or 10-bit with Full range only | 10-bit for Dogegen HDR10 |

Patch lists for ColourSpace are in [`tools/reference/`](../tools/reference/).
