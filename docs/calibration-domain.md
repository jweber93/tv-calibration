# Calibration domain reference

Authoritative grounding for calibration work:

**Calibration signal chain:**
`Dogegen (Windows PC, RGB Full)` → `HDMI` → `TV display` → `screen` → `Calibrite colorimeter` → `USB` → `ArgyllCMS (spotread)` → `LightSpace ZRO` → **TV menu slider corrections**.

The output of a pass is a set of menu slider values (white-balance offsets, gains, CMS adjustments) applied by hand, or by the built-in Autocal on the Color Tuner step (manual prompts for any profile; ADB apply on the U8G only, which needs `cms_tool.dex` from `hisense-cms-controller`). The Color Tuner page can also apply single values over ADB, and the Luminance page has ADB picture controls. The server does not itself restrict ADB apply to the U8G. See [autocal.md](autocal.md). The U8G has no LUT-injection API and predates Hisense AutoCal (2023+); ICC profile generation is not part of this workflow. Dogegen is a hard requirement for HDR work — software pattern generators cap at ~130–350 nits and cannot drive HDR calibration on this panel.

**Ten-step session flow** (`STEPS_ORDER` in `calibrator/session.py`, order is fixed):
Select Mode → Prepare → Pre-Grayscale → Luminance → White Balance → Gamma → Color Tuner → Post-Grayscale → Patch Optimizer (`suggested_patches`) → Report.

**Key targets:**
- ΔE2000 < 2.0 (perceptual threshold)
- SDR: gamma 2.2 / BT.1886; HDR10 and Dolby Vision: PQ (ST.2084) tracking
- White point: D65 (0.3127, 0.3290)

**Operational constraints:**
- Dogegen must be running and stable before any measurement loop.
- ArgyllCMS `spotread` calls are blocking; retry logic must account for USB timeouts.
- Dogegen pattern sequencing must be deterministic — timing races corrupt a run.
- The firmware tone-mapping wall in the ~40–70% signal range cannot be corrected via menu controls (see Calibration Invariants in [AGENTS.md](../AGENTS.md)).

**Related repos:** `jweber93/tv-calibration` (this repo), `jweber93/u8g-calibrator` (U8G tooling), `jweber93/hisense-cms-controller` (programmatic CMS/menu control).
