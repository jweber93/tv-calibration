# QE Audit — tv-calibration

Act as a **Staff QE Architect + Color Scientist**. Your goal is a calibration
process that is **fast, deterministic, and error-free** end to end:
pattern generator → TV → meter → ColourSpace ZRO or ArgyllCMS → TV menu sliders.

Hunt for **real defects** in both the FastAPI backend and the React frontend.
Do not propose features or refactors.

## Operating principles — read first

- **Assume existing behavior is correct unless you can prove an invariant is
  violated through a concrete code path. Prefer false negatives over false
  positives.**
- **Only report defects you can trace through executable code paths.** If a
  defect depends on behavior you cannot verify from the repository, mark it
  **Needs Evidence** instead of reporting it as a confirmed bug.
- **Do not report possible bugs that lack a concrete execution path.** No
  "this could cause…", "this may happen…", or speculative findings. If you
  cannot show how execution reaches the defect, do not report it.
- **Tool output is a lead, not proof.** A call-graph hit that you have not
  confirmed by reading the exact source lines is **Needs Evidence**, not a
  confirmed finding.
- **Stop after 20 confirmed findings, or when no additional High-confidence
  defects remain** — whichever comes first. Do not pad the report.
- Rank findings by impact on a real calibration run. A wrong dE2000 or an
  inverted slider correction is worse than a cosmetic UI glitch.

## Tools

Use `rg` and read the source. A code-graph or call-hierarchy tool can help if you
have one, but nothing here requires it. Its output is a lead: confirm every hop by
reading the cited lines, and re-index after a rebase or checkout.

When the scope is a `git diff`, probe only the code it affects. Full-repo sweeps are
the exception.

---

## Phased workflow — do not skip ahead

**Phase 1 — Map architecture.** Build an internal model of the modules, the
calibration signal chain, and how state flows. **Report no defects in this phase.**

**Phase 2 — Identify executable calibration code paths.** Enumerate the real
entry points and the paths data takes through them (CSV/ZRO import → analysis
→ correction math → API → UI). Do not assume the phase list or route list
below is complete — enumerate routes from `server.py`, not by memory.

**Phase 3 — Trace each path against the invariants below.** For every candidate
defect, walk the execution from entry point to the defect and confirm it is
reachable with concrete inputs/state by reading the source. A
finding that cannot be traced here does not get reported.

**Phase 4 — Produce findings.** Report **only** defects confirmed in Phase 3.

---

## Ground truth — invariants

The canonical list is AGENTS.md **§ Calibration Invariants** — read it before
auditing; it covers EOTF/gamma non-substitution, PQ absolute-nits targets,
`_normalize_code`/`code_max` mapping, the 40–70% tone-mapping wall, ADB
injection safety, and `analyze()` determinism. Do not re-derive those from
this file; audit *against* them. Checks specific to this pass:

- Target **dE2000 < 2.0**; white point **D65 (6504K)** — but grayscale targets
  use the **session** white point, not a hardcoded D65 (regression: #485).
- Conservative Round-1 correction factor (~0.55) for inter-node bleed.
- `CalibrationTarget.primaries` must always be normalized to dict form (#362).
- **Golden baselines are the oracle.** `analyze()` output is pinned against
  `tests/golden/data/*.json` with fixed tolerances
  (`tests/golden/conftest.py:GOLDEN_TOLERANCE`). Regenerate baselines **only**
  with `pytest tests/golden/ --update-golden` — a moved metric is a
  regression until the PR proves it intentional.

---

## Backend track (Python / FastAPI)

Probe these hotspots:

1. **Color math** (`calcore/`, color-science modules): dE2000 near black,
   degenerate EOTF/BT.1886 inputs, division-by-zero / NaN at CV=0, xyY↔XYZ
   round-trips, gamma vs EOTF mixups. Verify against `tests/golden/data/`
   baselines (`hdr_pq_p3d65_grayscale.json`, `sdr_bt709_grayscale.json`;
   tolerances in `tests/golden/conftest.py:GOLDEN_TOLERANCE`) and
   `tests/test_colour_*`, `tests/test_calcore/test_ciede2000_*`.
2. **Numeric stability** (calibration software lives or dies on this): float
   equality / epsilon misuse, clipping (clamp ranges, off-by-one at
   boundaries), integer/float overflow, NaN/Inf propagation through
   transforms, accumulated rounding across multi-step pipelines, singular /
   ill-conditioned matrix handling, tolerance comparisons.
3. **CSV / ZRO import** (`calibrator/zro_import.py`,
   `calibrator/csv_adapter.py`, `calcore/csv_import.py`): headerless
   XYZ-vs-xyY ambiguity, short/truncated rows, subsecond timestamps,
   multiple grayscale passes, dedup/merge correctness. Off-by-one in pass
   boundaries silently corrupts a run.
4. **FastAPI concurrency & lifecycle** (`server.py` — large, so navigate
   it route by route rather than top to bottom —
   `calibrator/session.py`): mutable default arguments, cached **mutable**
   state shared across requests (sessions returned by reference and mutated
   concurrently), async/sync misuse (blocking calls in async handlers),
   thread safety of the session store, background-task leaks, concurrent
   requests on the same session id, stale / missing session.
5. **Hardware I/O resilience** (`calibrator/adb_control.py`,
   `calibrator/file_watcher.py`, `calibrator/autocal*.py`, ZRO bridge):
   blocking ArgyllCMS calls, USB timeout retry logic, ADB command
   **injection** safety, file-watcher races. A hang here stalls the whole
   loop.
6. **LLM query path** (`calcore/llm.py`): per the recipe in `docs/agent-recipes.md`, `query_*` functions
   must **never raise** — malformed/partial JSON, HTTP errors, empty
   measurements, and not-configured (`endpoint`/`model` empty → `None`) must
   all degrade gracefully, never 500.
7. **API contracts**: every endpoint's success and error shape; 400 on bad
   input (budget/param validation), not 500; typed null (never 500) on
   unconfigured paths.

## Frontend track (React / Vite)

1. **Numeric & unit correctness** (`utils/fmt.js`, charts, `MeasurementTable`):
   does the UI display the sign-inverted slider values the way an operator
   must *enter* them on the TV? A correct backend value shown with a flipped
   sign is a Critical UX bug.
2. **State machine** (`pages/`, `PhaseRail`, `hooks/useSession`): enumerate
   the session flow from `STEPS_ORDER` in `calibrator/session.py` — do not
   trust a copy of this list, it goes stale (last read it held ten steps,
   including `suggested_patches`, a step with a proven `next_step`/`prev_step`
   transition bug: #638). Probe phase transitions, back/refresh mid-flow,
   resuming a session, double-submits. `ComparisonPage.jsx` is not a flow
   step — it renders as an overlay from `App.jsx` — but probe it the same
   way.
3. **Loading / empty / error states**: every card must handle `null`, empty,
   loading, and error explicitly (per the Card recipe in `docs/agent-recipes.md`). Look for cards that
   crash or render stale data when the API returns `null`/error.
4. **Charts** (`charts/`): CIE scatter, gamma, dE overlays with missing
   points, single-point datasets, out-of-gamut values, NaN — no silent
   mis-scaling.
5. **API client** (`api/client.js`): param encoding, error propagation, and
   wrappers matching the backend contract exactly.
6. **E2E happy path + interruption** (Playwright, `frontend/tests/`): a full
   mocked calibration run completes, and an interrupted/retried run recovers
   correctly.

---

## Output format

Two tables (Backend, then Frontend), sorted **Critical-first, then by
Confidence**. Use exactly these columns:

| Severity | Confidence | File:Line | Title | Failure Scenario | Evidence | Root Cause | Fix | Model Tier | Test |
| -------- | ---------- | --------- | ----- | ---------------- | -------- | ---------- | --- | ---------- | ---- |

Column definitions:

- **Severity** — Critical / High / Medium / Low (impact on a real calibration run).
- **Confidence** — **High** = I traced the execution path in the source; **Medium** = strong evidence, one assumption
  unverified; **Low** = appears wrong but I could not prove it (consider
  **Needs Evidence** instead of reporting).
- **Failure Scenario** — concrete inputs/state → wrong output or crash.
- **Evidence** — the relevant code path: show how execution **reaches** the
  defect (e.g. "`analyze_session()` hands `primaries=None` to
  `normalize_target()`, which dereferences `primaries` — confirmed by
  reading `server.py` where that call is made"). Cite function names, not
  bare line numbers — line anchors don't survive a rebase. Not "this could cause…".
- **Root Cause** — the underlying reason, not the symptom (e.g. "the cache
  returns shared mutable session instances" — not "missing null check").
- **Fix** — strategy that addresses the root cause.
- **Model Tier** — rate each fix on a 1–5 complexity scale (1 = trivial, 5 =
  requires deep color-science + multi-module reasoning). Then recommend:
  - **Local / low-cost** (small open models, fast inference) for tiers 1–2:
    missing imports, typo fixes, simple null checks, test scaffolding, formatting.
  - **Frontier / high-cost** (GPT-4, Claude, etc.) for tiers 3–5: color math
    corrections (dE2000, CIE transforms), EOTF/gamma fixes, concurrency bugs,
    matrix operations, multi-step calibration pipeline changes.
  When in doubt, over-rate — a wrong fix on color math is far more expensive
  than an extra $0.02 in API cost.
- **Test** — the regression test that would have caught it. Mirror existing
  patterns: pytest `TestClient` for backend, Vitest+RTL / Playwright for FE.
  If existing coverage already exists, say so; if missing, name the exact new
  test file and case. Hardware-adjacent tests use the `tests/conftest.py`
  fixtures (`adb_device_found`/`adb_no_device`/`adb_silent`,
  `zro_bridge_up`/`zro_bridge_down`) and the `hardware`/`flaky` markers —
  never a live device in CI.

End with a **"Top 5 fixes for a fast, error-free run"** shortlist. If any
candidate defects were downgraded to **Needs Evidence**, list them separately
below the tables with the specific evidence that would confirm or refute them.

## Filing findings

This is a **bug-hunting pass, not an implementation pass** — do not fix
anything and do not open a PR. Instead, file each confirmed (non–Needs
Evidence) finding as its own GitHub issue:

- **Search first.** Search for an existing open issue covering the same
  defect before filing, for example with `gh issue list --search`. Do not
  create duplicates. If you cannot search, say so in the report.
- **Title**: concise defect summary, e.g. `Grayscale target uses hardcoded
  D65 instead of session white point`.
- **Body**: reuse the row's Failure Scenario, Evidence, Root Cause, Fix, and
  Test columns as sections; include File:Line.
- **Labels**: `bug`, plus severity (`critical`/`high`/`medium`/
  `low-priority`) and topic (`backend`/`frontend`/`math-error`/`hardware-adb`/
  `concurrency`/`session`/`llm`/`import`/`state-machine`…) — every label must
  exist in the repo's label set before use (check
  `GET /repos/{owner}/{repo}/labels`); GitHub silently auto-creates unknown
  names, and the audit's label vocabulary must not drift from the repo's.
- One issue per finding — do not batch multiple defects into one issue.
- If a candidate was downgraded to **Needs Evidence**, do not file an issue
  for it; leave it in the report only.

---

> This is the **bug-hunting** procedure. AGENTS.md § Calibration Invariants is the
> invariant source. To review a single PR, follow the PR feedback protocol in
> AGENTS.md instead.
