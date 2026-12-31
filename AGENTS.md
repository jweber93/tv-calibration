# Agent Instructions — tv-calibration

> Contributing by hand? Start with [CONTRIBUTING.md](CONTRIBUTING.md). This file is for coding agents; the calibration invariants below apply to everyone.

## Repo Context
- Stack: Python / FastAPI backend, React + Vite frontend (built into `static/`), ArgyllCMS (`spotread`), LightSpace ZRO (ColourSpace), Dogegen hardware pattern generator, Docker.
- Supported TVs are profiles in `calibrator/profiles.py` (`TV_PROFILES`: Hisense U8G, TCL 7105X, LG OLED55B7A, Vizio V4K55M). The U8G is the reference panel; **do not assume it is the only target** — resolve model-specific behaviour through the profile, not hardcoded constants.
- Reference hardware: Calibrite ColorChecker Display Plus colorimeter; Dogegen on a Windows PC (RGB Full output).
- Two package roots: `calcore/` = pure color-science/analysis (no hardware, no FastAPI); `calibrator/` = session state, hardware I/O, reports. Keep that boundary — `calcore` must not import hardware or web modules.
- Purpose: automated TV display calibration.

## Build, Test & CI

Run these before claiming work is done; CI (`.github/workflows/ci.yml`) enforces all of them.

- Backend: `pytest -m "not hardware" -n auto --dist worksteal` (CI matrix: Python 3.11 / 3.12 / 3.13). Coverage floor is **80%** across `calcore`, `calibrator` and `server.py` (`--cov-fail-under=80`); new backend code needs tests or CI fails.
- `--strict-markers` is on. Only use markers declared in `pyproject.toml`: `hardware`, `slow`, `integration`, `flaky`. Real-device tests carry `@pytest.mark.hardware` and are excluded in CI — never make a non-hardware test depend on a live device, ZRO bridge, or colorimeter. Mock via the `tests/conftest.py` fixtures (`adb_device_found`/`adb_no_device`/`adb_silent`, `zro_bridge_up`/`zro_bridge_down`). CI sets `DOGEGEN_PATH`, `ZRO_BRIDGE_URL`, `LITELLM_ENDPOINT`, `LITELLM_MODEL` empty so hardware/LLM paths are stubbed.
- Tests run in parallel and in no fixed order. `tests/conftest.py` resets the `server.py` globals and the file-watcher singleton around every test; when you add module-level state to either, reset it there.
- Prefer deterministic tests: shorten the interval under test and wait on a condition, never on a fixed sleep. Reach for `@pytest.mark.flaky(reruns=2, reruns_delay=1)` only when timing genuinely can't be removed.
- Lint: `ruff check .` (line-length 100). Only `E,F,W,B,C4,SIM` are enforced; the `ignore` list in `pyproject.toml` is skipped, and `UP` and `I` are not selected, as pre-existing debt — **do not do drive-by cleanup of ignored-rule violations.**
- `python -m compileall calcore calibrator server.py cli.py` must pass (CI compiles before testing).
- Frontend (from `frontend/`): `npm run lint`, `npm run test:unit` (Vitest), `npm run build`, `npm run test:e2e` (Playwright). Commit rebuilt `static/` when frontend source or dependencies change; CI rebuilds it and fails on any difference.
- Security gates: `bandit -r calcore calibrator server.py cli.py -c pyproject.toml` (HIGH severity fails the build) and `bash scripts/check-repo-hygiene.sh` (rejects tracked-but-gitignored files and developer home paths like `/Users/<name>/` or `C:\Users\<name>\`). Never commit machine-local absolute paths or `.claude/settings.local.json`.

## Verify the Running App

Passing tests are not enough for a change to what the server or UI does. Run the app and try to break the change. Skip this for docs-only or tests-only changes.

1. Work in a scratch `git worktree`, not the maintainer's checkout. `.sessions/` and `.prefs/` are written next to `server.py`, so a test run would mix with real calibration data.
2. Start it with hardware and LLM stubbed: `DOGEGEN_PATH= DOGEGEN_AGENT_URL= ZRO_BRIDGE_URL= LITELLM_ENDPOINT= LITELLM_MODEL= TVCAL_HISTORY_DIR=<scratch dir> uvicorn server:app --host 127.0.0.1 --port <free port>`
3. Drive the normal flow over HTTP: `POST /api/session` → `/mode` (`SDR`, `HDR10` or `Dolby Vision`) → `/prepared` → `/import/zro` → `GET /report`. `FULL_CSV` in `tests/test_zro_import.py` is a usable export. For a UI change, also click through it in a browser.
4. Try to break what you changed: empty, junk and truncated files, `nan`/`inf` values, the same request twice, steps out of order, an unknown session id.
5. After every bad input, `GET /api/session/{sid}` must still return 200. Then restart the server and check it again; bad data saved to disk survives a restart.
6. For a bug fix, run the same steps on `main` first and confirm they fail. A check that passes on both sides proves nothing.
7. In the PR, list what you ran and the status codes you got. If the app did not start, paste the error.

## Calibration Invariants — validate before changing analysis or color math

`calcore/analysis.py` output is a protected contract. Any change to ΔE, gamma, EOTF, gamut, or target math must be verified against reference behaviour, not eyeballed.

- **Golden regression.** `tests/golden/` pins `analyze()` output against baselines in `tests/golden/data/*.json` with fixed tolerances (`conftest.py:GOLDEN_TOLERANCE`). A metric that moves is a regression until proven intentional. Regenerate baselines **only** with `pytest tests/golden/ --update-golden`, and review the JSON diff in the PR — never edit a baseline to make a test pass without explaining the movement.
- **Determinism.** `analyze()` must return identical results for identical input (`test_analyze_is_deterministic`). No RNG, dict/set-iteration, or wall-clock dependence in the analysis path.
- **PQ / HDR targets are absolute nits.** ST.2084 maps signal directly to nits, hard-clipped at the display's measured peak — it is *not* scaled to peak. See `calcore/eotf.py:pq_target_nits` and its docstring (regressions guarded by PRs #561/#569/#570). Do not reintroduce peak-relative PQ scaling.
- **Limited vs full range.** Code values pass through `calcore/models.py:_normalize_code` and `AnalysisConfig.code_max` (8-bit → 255, 10-bit → 1023; limited range 16–235 / 64–940). Saturation-bucket thresholds are derived from `code_max`, not hardcoded (PRs #547/#564/#572). Preserve this whenever touching code→stimulus mapping.
- **Firmware tone-mapping knee.** The U8G firmware tone-maps in the ~40–70% PQ range; gamma plans must guard against it (PR #570) and menu sliders can't correct it. Don't "fix" measured deviation there by changing math.
- **ADB command safety.** `calibrator/adb_control.py:_cms_tool` rejects shell metacharacters at the adb-shell layer even though callers validate upstream (`tests/test_adb_control_injection.py`, Issue #151). Never build adb shell strings from unvalidated input.
- **White-point mode** (hardware sessions): the colour-temperature preset differs by TV (`Warm` or `Warm2`). Read it from the profile in `calibrator/profiles.py`.
- **Local Dimming / FALD is mode-dependent — never a single all-sessions value.** SDR: set **Off** during measurement so the backlight is stable and grayscale/gamma reads are repeatable (the TCL and Vizio profiles list this in `DISABLE_BEFORE_CAL`; the U8G profile's `CONFIGURE_FOR_CAL` covers HDR only). HDR: **leave it at the real viewing setting (usually High on the U8G)** — the panel needs FALD to reach HDR peak, and measuring with it off wouldn't represent actual viewing (see the HDR prepare steps in `calibrator/session.py`).

## Rules from Past Bugs

- Reject non-finite measurements, and out-of-range request parameters or absolute control values. Keep the deliberate clamps (relative CMS adjustments, LLM-suggested patch codes, code-to-stimulus conversion).
- When scoring the current step, use `get_phase_measurements` and pass `get_phase_references` to `analyze()` (both in `calibrator/utils.py`). Reports and comparisons select their own passes.
- Write persisted state with `atomic_write_text` in `calibrator/utils.py`.
- Validate the whole request before changing any state. Some endpoints still don't (#883).
- A fix to one import path needs checking in the others; `tests/test_import_path_parity.py` covers part of this.
- A failed save must reach the user as a warning; don't raise, since the in-memory data is still usable. `save_session` only logs it today (#878).

## Read Before You Start

| Before you | Read |
| --- | --- |
| Add, change or review an LLM query, FastAPI endpoint, frontend card or TV profile | [docs/agent-recipes.md](docs/agent-recipes.md) — copy the named reference; don't invent a new shape |
| Work on calibration behaviour, the session flow or hardware | [docs/calibration-domain.md](docs/calibration-domain.md) |
| Hunt for bugs across the repo | [QE_AUDIT.md](QE_AUDIT.md) |

## Standard Commands

**Any code change** ("resolve issue [URL]", "fix bug", "debug", "work on", "implement feature"):
- Read the relevant code before writing any. Fix the root cause, reuse existing patterns, and flag scope creep before proceeding.
- For a feature, first write a 5-bullet plan with assumptions and flag hidden complexity.
- Add unit and integration tests and update docs.
- Finish with the **Git Workflow** below.

**"audit codebase"**: act as Principal Engineer + Color Scientist. Look for bugs, color-math errors and hardware-comm bottlenecks. File one GitHub issue per finding (title, description, existing labels, root cause, fix plan) formatted for an agent to execute. Rate complexity 1–5 and recommend a model tier: small/local for 1–2 (imports, typos, null checks, scaffolding), frontier for 3–5 (color math, EOTF/gamma, concurrency, matrix ops).

When I say **"give PR feedback"**, **"review this PR"**, or **"PR feedback for [number/URL]"**, execute the PR Feedback Protocol:
- Read the full PR description and diff before commenting — no partial reviews
- If the PR changes server or UI behaviour, follow **Verify the Running App** on both `main` and the PR head, and report both results. Read the diff before running code from an outside contributor
- **Actionable** means the finding identifies a defect worth delaying merge over. Prioritize: 1) incorrect behavior, 2) security, 3) data loss, 4) races/concurrency, 5) missing/incorrect tests, 6) CI failures, 7) violations of documented conventions in this file or the docs it links to
- **No speculation.** Only report issues you can explain from the diff or repo context. If unsure, ask a question instead of reporting a bug
- Ignore pure style; treat style that impacts correctness/maintainability (swallowed exceptions, ignored return values, inconsistent locking, unsafe optional handling) as actionable
- Before posting, check existing threads and skip duplicates unless adding materially new information
- Format every finding as:
  ```
  Finding:
  - Severity: blocker | high | medium
  - File: path:line (reference the changed lines; exact numbers may not survive a rebase)
  - Problem:
  - Why it matters:
  - Suggested fix:
  ```
- **Never invent findings.** If nothing actionable is found, say so explicitly
- **Post the review as a comment on the PR** via the GitHub MCP tools — not just in chat

## Git Workflow
1. `git checkout -b [feat|fix|chore]/[short-slug]`
2. Atomic commits, imperative mood, <72 chars, no "fix"/"update"/"misc"
3. `git push -u origin HEAD`
4. **Open a draft PR immediately after first push** — always, without being asked
5. At least one commit message references the issue: `(#[issue-number])`
6. PR body **must** include `Closes #[issue-number]` to auto-close on merge.
   - If given a description rather than a URL, search for a matching open issue first.
   - If no issue exists yet, **create one first** before opening the PR.
   - Exception: pure documentation-only changes may skip issue creation if self-evident — note this in the PR body (e.g. "Doc-only change; no issue created").
7. **The PR body must satisfy `.github/pull_request_template.md`**, which CI enforces (`pr-template.yml`, re-run whenever the body is edited; check a draft with `python3 scripts/check_pr_template.py body.md`). Required headings, verbatim: `## 📺 Overview`, `### What does this PR do?`, `## 🛠️ Technical Context & Implementation`, `## 🧪 Testing & Validation`, `## 🧼 Checklist`. At least one `**Type of change:**` box must be `[x]`, and `**The Problem:**` / `**The Solution:**` must have inline content.

## Post-Merge Cleanup

When I say **"cleanup"**, **"branch was merged"**, or **"PR [number] merged"**, execute the Cleanup Protocol:
- `git fetch -p` to prune remote tracking refs
- `git checkout main && git pull origin main`
- `git branch -d [merged-branch]`
- List any stale fix/* or feat/* branches older than 7 days
- Report what was cleaned

> Auto-delete on GitHub is handled by `.github/workflows/cleanup.yml` — you only need the local steps above.

## Non-negotiables
- Tests must pass. Never leave broken tests, and never mark a test `flaky`/`skip` to dodge a real failure.
- If blocked on **missing information** (credentials, hardware specs, unclear requirement), stop and report. Minor implementation ambiguity → make a reasonable choice and document it in the commit message.
- No TODOs or placeholders. Production quality only.
- **Every task that touches code ends with a pushed branch and an open draft PR** (see Git Workflow).
- **Complete the full task autonomously end-to-end.** Do not pause between steps to ask for confirmation on work already scoped.

## State & Storage

All runtime state is file-based, auto-created, and **gitignored — never commit these** (the `check-repo-hygiene.sh` gate rejects them):

- `.sessions/` — one JSON file per calibration session (`server.py:SESSION_STORE_DIR`).
- `.calibration-history/{tv_key}/` — `sessions.jsonl` (one line per completed session and mode, **newest at bottom**) plus `baseline.json` (first-ever session, kept as the improvement reference). Full report payloads are kept per session and mode under `.calibration-history/_snapshots/`. `{tv_key}` derives from the TV profile; root is overridable via `TVCAL_HISTORY_DIR` (`calibrator/history.py`).
- `.prefs/.prefs.json` — user prefs (watch path, LLM endpoint, Dogegen config, ZRO bridge URL, autocal apply mode/damping/iteration cap). Loaded at startup; env vars set initial values, the file overrides them. Written **atomically** (`.tmp` + replace, `_save_prefs` in `server.py`) on every UI change — preserve that pattern when adding a persisted pref. Lives inside its own `.prefs/` directory rather than being bind-mounted directly (`server.py:_PREFS_DIR`), since mounting a single host file that doesn't exist yet makes Docker create a directory in its place instead.
