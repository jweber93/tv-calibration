# CLI and API

Analyze measurements from the command line, compare calibrations, or call the server directly.

| Section | Covers |
| --- | --- |
| [Command Line](#command-line) | One-off analysis, watching a file, comparing reports |
| [Compare Sessions](#compare-sessions) | Comparison in the app and over HTTP |
| [Suggested Patches](#suggested-patches) | Model-generated patch lists |
| [Autocal](#autocal) | Run control and progress |
| [Other Endpoints](#other-endpoints) | Imports, reports, gamut, history and preferences |

A running server lists every endpoint and request body at `http://localhost:8000/docs`.

## Command Line

Analyze a CSV with RGB code values and xyY readings:

```bash
python cli.py --csv measurements.csv --mode sdr --eotf bt1886 --target-space bt709 --code-max 255
```

The defaults are for 10-bit HDR: `hdr`, `pq`, `p3d65` and `1023`. Set all four for SDR, as above. A header row of `R,G,B,Y,x,y` is accepted.

This parser is separate from the web app's ColourSpace importer. It does not read ColourSpace's tab-separated measurement log.

Add `--watch` to repeat the analysis when the file changes. Run `python cli.py --help` for every option.

To compare two reports saved with **Download JSON**:

```bash
python cli.py compare before.json after.json
```

Files from `.sessions/` are not reports, so their results appear as blanks or `n/a`.

Both commands can use a language model. Pass `--llm-endpoint` and `--llm-model`, or set `TVCAL_LLM_ENDPOINT`, `TVCAL_LLM_MODEL` and `TVCAL_LLM_API_KEY`.

## Compare Sessions

Choose **Compare** in the app header, or use the API:

| Request | Returns |
| --- | --- |
| `GET /api/report/compare?a={id}&b={id}` | JSON |
| `GET /api/report/compare?a={id}&b={id}&format=html` | Side-by-side HTML |
| `GET /api/report/compare?a={id}&b={id}&format=pdf` | PDF |
| `POST /api/report/compare/delta_summary?a={id}&b={id}` | A short written summary; needs a model |

`tv_mismatch` and `mode_mismatch` tell you when the sessions used different TVs or signal modes.

## Suggested Patches

`GET /api/session/{sid}/suggested-patches?budget=30` asks the configured model for a patch list that samples more densely where error is highest. `budget` can be 1 to 200.

`POST /api/session/{sid}/suggested-patches/run` sends a list to the ZRO Bridge in batches of five.

> [!NOTE]
> The bridge does not display the requested colors, so each reading describes whatever is already on screen. XYZ readings are saved as `sequence_readings` but not analyzed.

If a later batch fails, the response keeps the earlier results and sets `complete` to `false`.

## Autocal

| Request | Purpose |
| --- | --- |
| `POST /api/session/{sid}/autocal/run` | Start a run; see the [options](autocal.md#tuning) |
| `POST /api/session/{sid}/autocal/confirm` | Continue after a manual change; send `{"wait_id": ...}` from the latest `autocal_waiting` event on `/autocal/stream`. Missing, stale, or wrong ids return `{"status":"not_waiting"}` |
| `POST /api/session/{sid}/autocal/stop` | Stop the run |
| `GET /api/session/{sid}/autocal/history` | Iterations from the last completed run |
| `GET /api/session/{sid}/autocal/stream` | Progress events (SSE) |

## Other Endpoints

| Request | Purpose |
| --- | --- |
| `POST /api/session/{sid}/import/zro` | Import a ColourSpace export |
| `POST /api/session/{sid}/import/generic?format=xyY` | Import another CSV; `format` is `xyY` or `XYZ` |
| `GET /api/session/{sid}/report` | Report as JSON; add `/html` or `/pdf` for other formats |
| `GET /api/session/{sid}/history` | Earlier calibrations of the same TV |
| `GET /api/session/{sid}/gamut/diagnosis` | Which colors are too far off to correct within the ADB control range |
| `GET /api/session/{sid}/llm/stream` | Model output events (SSE) |
| `GET /api/prefs`, `POST /api/prefs` | Read or change saved preferences |
| `GET /api/logs/stream` | Server log lines (SSE), also shown under **Server Logs** in the app |
