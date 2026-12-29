# Recipes — copy these patterns

> These are the repeatable shapes in this codebase. A ticket may say *"follow the
> LLM-query recipe"* or *"follow the endpoint recipe"* instead of re-describing the
> steps. **Copy the named reference implementation; do not invent a new shape.**
> A first-of-a-kind pattern is a design decision — flag it, and add a recipe once it lands.

### Recipe: add an LLM query function (`calcore/llm.py`)

Reference implementation: **`query_patch_optimization`** (`calcore/llm.py`). Every
`query_*` / predict function that returns structured data follows this shape; a few
differ (`query_remediation` returns a plain dict, `predict_next_settings` has its
own system prompt, and `query_gamut_advice` and `query_delta_summary` return prose).

1. Define a `@dataclass` for the structured result with a `to_dict()` method (see
   `PatchOptimization`, `PassDecision`, `PredictedSettings`).
2. First line of the function: `if not llm.endpoint or not llm.model: return None`.
3. Short-circuit before any network call when the inputs can't produce a result
   (empty measurements → `return None`; no history → cold-start dataclass).
4. Build the prompt as a strict-JSON instruction. System message:
   `"You are a strict JSON-only responder. Output only valid JSON."`
5. Reuse the shared helpers — **do not hand-roll requests**:
   - `url = resolve_endpoint(llm.endpoint)`
   - `req = _build_request(url, body, llm)` (handles auth + provider headers)
   - body uses `temperature=0.0` and `timeout=min(llm.timeout, <N>)`
   - parse with `content = _extract_json(choices[0]["message"]["content"].strip())`
6. Exception handling — copy verbatim from `query_patch_optimization`: separate
   `except urllib.error.HTTPError`, `except json.JSONDecodeError`, and
   `except Exception` blocks that `logger.error(...)` and `return None`. **Never
   raise out of a `query_*` function** (except `call_llm`, the older reactive path).
7. Test: mirror `tests/test_llm_parse.py` / `tests/test_suggested_patches.py` —
   `unittest.TestCase`, patch `urllib.request.urlopen` to return canned JSON, assert
   the parsed dataclass. Add a not-configured case (endpoint/model empty → `None`)
   and a no-network short-circuit case.

### Recipe: add a FastAPI endpoint (`server.py`)

Reference implementation: **`get_suggested_patches`** (`server.py`).

1. Add imports to the existing grouped import blocks — don't scatter new import lines.
2. `session = store.get(sid)` to load session state.
3. LLM-gated endpoints return a typed null when the LLM is not configured, never a
   500. Input checks may come first (the reference rejects a bad `budget` and
   missing measurements with 400 before this guard):
   ```python
   llm_cfg_dict = session.get("llm_config", {})
   if not (llm_cfg_dict.get("endpoint") and llm_cfg_dict.get("model")):
       return {"<key>": None, "reason": "LLM not configured"}
   ```
4. Build config with `LLMConfig.from_dict(llm_cfg_dict, default_timeout=<N>)`.
5. Validate params and `raise HTTPException(400, "...")` on bad input (see the
   `budget` check in `get_suggested_patches`).
6. Return a small JSON dict with a stable contract. When a result has `to_dict()`,
   return `{"<key>": obj.to_dict()}`.
7. Test: mirror `tests/test_suggested_patches.py` — `TestClient`, drive the
   session via the real API (`POST /api/session`, `/mode`, `/prepared`, CSV upload),
   assert the response shape. Cover the not-configured path explicitly. Server globals
   are reset for you by the autouse fixture in `tests/conftest.py`.

### Recipe: add a frontend card + test (`frontend/src/`)

Reference implementations: **`frontend/src/components/ActionPlan.jsx`** +
**`ActionPlan.test.jsx`**; API wrappers in **`frontend/src/api/client.js`**.

1. Add ONE wrapper to `client.js` next to the related ones. GET-with-params uses the
   `new URL(...).searchParams` pattern from `getSuggestedPatches`; simple calls use
   `api.get` / `api.post`.
2. Create `frontend/src/components/<Name>Card.jsx` using the shared `Card.jsx`.
   Handle every state explicitly: `null`/empty → render nothing or a muted line;
   loaded → the real content. Read-only unless the ticket says otherwise — **do not
   add apply/automation paths a ticket didn't ask for.**
3. Mount it in the relevant `frontend/src/pages/` page using that page's existing
   session-id source. Do not add a new route unless asked.
4. Test: mirror `ActionPlan.test.jsx` — Vitest + RTL. Mock the `client.js` wrapper
   with `vi`, and assert: empty/null renders nothing, loaded renders the key fields,
   any button calls its wrapper with the expected args.

### Recipe: add a TV profile (`calibrator/profiles.py`)

Reference implementation: **`_build_u8g_profile`**. Write a `_build_<model>_profile()`
returning a fully-populated `TVProfile`, then register it in the `TV_PROFILES` dict
keyed by `short_name`. Encode menu paths, control names, and per-mode calibration
guidance in the profile — do not branch on model name in calibration logic.

Set the capability fields that apply; the guidance code reads them:

- `gamma_point_control`: the name of the TV's per-level gamma menu, if it has one that
  moves in 5-point steps. Leave it empty for preset-only TVs.
- `supports_adb_cms`: `True` only if `calibrator/adb_control.py` can write this TV's
  color controls. It uses Hisense's own video API.

If a TV needs behaviour no field describes, add a field with a safe default instead of
checking the model. Test: extend `tests/test_profile_capabilities.py`.
