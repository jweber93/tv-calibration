## 📺 Overview
<!-- A brief summary of the changes and the problem they solve. -->

Closes #

### What does this PR do?
* **Type of change:** [ ] Bug fix | [ ] New feature | [ ] Refactoring | [ ] CI/CD or Tooling
* **Component(s) affected:** [e.g., ArgyllCMS wrapper, UI/Display output, Python data orchestration]

---

## 🛠️ Technical Context & Implementation
<!-- Think of this as the "architectural diff" for the reviewer. -->

* **The Problem:**
* **The Solution:**
* **Impact on existing workflows/APIs:**

### Mathematical / Data Integrity Checks (If Applicable)
* [ ] Matrix transformations or LUT calculations have been validated.
* [ ] Floating-point precision or data truncation risks have been addressed.

---

## 🧪 Testing & Validation
<!-- How can the reviewer be sure this works? -->

### Environment Details
* **OS:** [e.g., macOS / Windows 11 / Linux]
* **TV and meter:** [e.g., Hisense U8G with a ColorChecker Display Plus, or "none, mocked"]

### Verification Steps
1. Run `pytest -m "not hardware" -n auto --dist worksteal`
2. For server or UI changes, follow **Verify the Running App** in `AGENTS.md` and list the status codes you got.
3. For calibration math changes, run `pytest tests/golden/ --no-cov` and explain any baseline movement.

### Firmware / TV Settings
<!-- Only if you tested on a real TV. Most changes don't need one; delete this section otherwise. -->
* [ ] Verified against target display firmware version
* [ ] Local Dimming set for the mode (SDR: Off; HDR: your real viewing setting)
* [ ] Correct white point mode used (the preset named by the TV profile)

---

## 📸 Visual Evidence (UI / Plot Changes)
<!-- Toggle this section if there are changes to GUI elements or generated color charts/plots. -->
<details>
<summary><b>Click to expand Visuals</b></summary>

### Before
<!-- Insert screenshot, gamut plot, or terminal output log here -->

### After
<!-- Insert screenshot, gamut plot, or terminal output log here -->

</details>

---

## 🧼 Checklist
* [ ] Code adheres to project style guidelines (formatting, typing, linting).
* [ ] Unit tests added/updated and passing.
* [ ] Documentation (README, inline docstrings) updated to reflect changes.
* [ ] No credentials, local absolute paths, or hardware-specific hardcoding leaked.
