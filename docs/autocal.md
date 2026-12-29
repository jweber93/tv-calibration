# Autocal

Autocal repeats the Color Tuner cycle for each color: measure, calculate a correction, apply it, measure again. It stops when the color is below ΔE 3.0 or reaches the iteration cap.

## Before You Start

Autocal triggers each reading through the [ZRO Bridge](measurement-hardware.md#zro-bridge). The `argyll` backend returns the reading directly; see its [limits](measurement-hardware.md#argyllcms-backend). The other backends trigger ColourSpace, and Autocal waits for the matching CSV import. For the ColourSpace route you need:

- the bridge running with the `pyautogui` backend
- Auto-Watch pointed at the ColourSpace export folder
- the color being tuned on screen, because Autocal does not change the pattern

## Run It

On the Color Tuner step, choose an apply mode and iteration cap, then **Start Autocal**.

| Apply mode | TVs | What happens |
| --- | --- | --- |
| Manual | Any with a profile | Autocal shows the change and waits. Make it on the TV, then choose **I made the change — Remeasure**. |
| ADB (auto) | Hisense U8G | Autocal writes the value and reads it back. If that fails, it falls back to a manual instruction. |

**Stop** ends the run, including one waiting for you.

## Tuning

Set defaults with `POST /api/prefs`, or override them for one run with `POST /api/session/{sid}/autocal/run`.

| Run option | Preference | Default | Range |
| --- | --- | --- | --- |
| `apply_mode` | `autocal_apply_mode` | `manual` | `manual` or `adb` |
| `damping` | `autocal_damping` | `0.6` | above 0, up to 1 |
| `max_iterations` | `autocal_max_iterations` | `8` | 1 to 50 |
| `skip_stalled_controls` | `autocal_skip_stalled_controls` | `false` | `true` or `false` |
| `bridge_timeout` | `autocal_bridge_timeout` | `30` seconds | 1 to 120 |
| `bridge_poll_interval` | `autocal_bridge_poll_interval` | `0.5` seconds | 0.05 to 5 |

Damping makes each step smaller than the full calculated correction. When a step overshoots the target, the next one is reduced further. `skip_stalled_controls` stops spending iterations on a control that has reached its limit of ±10.

`GET /api/session/{sid}/autocal/history` returns every iteration of the last run, which helps explain why a color stalled or oscillated. The other endpoints are in [CLI and API](cli-and-api.md#autocal).

## Automatic Apply Over ADB

ADB control uses Hisense's own video API and is specific to the U8G. It can set color tuner values, picture mode, brightness, contrast and saturation.

- `adb` must be on the server's `PATH`, and the TV must accept ADB connections. The Docker image does not include `adb`.
- The TV needs a helper file, `cms_tool.dex`. This repository does not include it. Set `TVCAL_CMS_TOOL_DEX` to its path before starting the server. When unset, the app's deploy action looks for `../hisense-cms-controller/tool/cms_tool.dex`, relative to this checkout.

Without both, use manual mode.
