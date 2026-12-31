# Contributing

Thanks for helping. Most changes need no TV, meter or pattern generator: the tests mock all hardware.

Good places to start:

- Issues labelled [good first issue](https://github.com/jweber93/tv-calibration/labels/good%20first%20issue)
- [Adding your TV](#add-a-tv)
- A CSV export that imports wrongly, attached to an issue

For a large change, open an issue first so we can agree on the approach.

## Set Up

You need Python 3.11, 3.12 or 3.13. Node.js 22 is needed only for frontend work.

```bash
git clone https://github.com/<you>/tv-calibration.git
cd tv-calibration
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
uvicorn server:app --reload --port 8000
```

A [dev container](.devcontainer/devcontainer.json) is also available. PDF export needs WeasyPrint's native libraries, listed in the [Dockerfile](Dockerfile).

The server writes sessions and preferences next to `server.py`. If you calibrate with the same checkout, use a separate clone or `git worktree` for development.

## Run the Checks

```bash
pytest -m "not hardware" -n auto --dist worksteal
ruff check .
bash scripts/check-repo-hygiene.sh
```

New backend code needs tests; CI fails below 80% coverage. On macOS, some tests in `tests/test_file_watcher.py` can fail because of [#886](https://github.com/jweber93/tv-calibration/issues/886). CI runs on Linux.

For frontend changes, run these from `frontend/`:

```bash
npm ci
npm run lint
npm run test:unit
npm run build
```

Commit the rebuilt `static/` folder with your change. CI rejects a stale bundle.

## Find Your Way Around

| Path | Contents |
| --- | --- |
| `calcore/` | Color science and analysis. It must not import hardware or web code. |
| `calibrator/` | Sessions, TV profiles, guidance, hardware and reports |
| `server.py` | FastAPI app |
| `frontend/` | React app, built into `static/` |
| `tools/` | Services that run on the Windows PC |

[Code recipes](docs/agent-recipes.md) show the pattern to copy for an endpoint, a UI card, an LLM query or a TV profile. The [calibration reference](docs/calibration-domain.md) explains the signal chain and targets.

## Add a TV

A TV is one profile in `calibrator/profiles.py`: its menu paths, control names, settings to change before calibrating, and quality limits.

1. Copy the profile closest to your TV. `_build_u8g_profile` is the fullest example.
2. Replace every menu path and control name with what your TV shows. Leave out anything you can't confirm.
3. Add it to `TV_PROFILES`.
4. Run the tests, then start the app and check each step for your TV.
5. In the pull request, give the model number and firmware version, and say what you checked on the real TV.

Put TV-specific behaviour in the profile. Don't check for a model name elsewhere in the code.

Can't write the profile yourself? Open a [TV request](https://github.com/jweber93/tv-calibration/issues/new?template=tv_request.yml).

## Change Calibration Math

Wrong math gives people wrong TV settings, so these changes get extra review. Read [Calibration Invariants](AGENTS.md#calibration-invariants--validate-before-changing-analysis-or-color-math) first, then run:

```bash
pytest tests/golden/ --no-cov
```

If a result moves on purpose, regenerate the baselines with `--update-golden` and explain the change in the pull request.

## Open a Pull Request

- Keep it to one topic, and link the issue with `Closes #123`.
- Fill in the [template](.github/pull_request_template.md). CI checks its headings, change type, component, problem and solution.
- Say what you tested and what you didn't. "No hardware" is a fine answer.
- Add a [changelog](CHANGELOG.md) entry if users will notice the change.

AI tools are welcome. You are responsible for the result, so read and test it before you submit. [AGENTS.md](AGENTS.md) has instructions for coding agents.

By contributing, you agree that your work is released under the [MIT License](LICENSE).
