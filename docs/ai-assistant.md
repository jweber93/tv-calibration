# AI Assistant

An optional language model can explain results and suggest the next adjustment. Calibration works the same without one.

| Section | Covers |
| --- | --- |
| [Connect a Model](#connect-a-model) | Settings on the Prepare page |
| [LiteLLM Proxy](#litellm-proxy) | Caching, hosted models and a local fallback |
| [What It Can Do](#what-it-can-do) | Features and how they are triggered |
| [What Is Sent](#what-is-sent) | Data included in a request |

## Connect a Model

On the Prepare page, open **AI Assistant**, enter the endpoint, model and API key, then choose **Save**. Any endpoint that accepts OpenAI-style chat completions should work.

**Test connection** checks the values without saving them, and clears the API key field. Enter the key again before you save.

The endpoint and model carry over to new sessions. The API key does not, so enter it for each session.

| Provider | Endpoint | Model |
| --- | --- | --- |
| Ollama | `http://localhost:11434` | A model you have pulled, such as `qwen2.5` |
| LiteLLM, run locally | `http://localhost:4000` | `tvcal-analyst` |
| LiteLLM, from Compose | `http://litellm:4000` | `tvcal-analyst` |
| OpenRouter | `https://openrouter.ai/api/v1` | An OpenRouter model ID |

The server makes these requests, not your browser. If the server runs in a container, `localhost` means that container.

`LITELLM_ENDPOINT` and `LITELLM_MODEL` seed the endpoint and model when no value is saved in the app; a saved value wins for that field, and an unrelated save does not pin the env values into prefs. The API key is never taken from the environment, so enter the LiteLLM master key in the app (or for each session). The Unraid template no longer offers `OPENROUTER_API_KEY`: only the LiteLLM proxy itself uses that variable. The [command line](cli-and-api.md#command-line) uses its own `TVCAL_LLM_*` variables.

## LiteLLM Proxy

[`litellm_config.yaml`](../litellm_config.yaml) routes requests to hosted or local models, configures a one-hour response cache, and falls back to a local model if the hosted one fails.

| Model name | Routes to |
| --- | --- |
| `tvcal-analyst` | Claude Sonnet through OpenRouter; falls back to `tvcal-analyst-local` |
| `tvcal-analyst-gpt` | GPT-4o through OpenRouter |
| `tvcal-analyst-local` | Qwen 2.5 on Ollama |
| `tvcal-analyst-lite` | Llama 3.1 8B on Ollama |

Run it locally, with `OPENROUTER_API_KEY` set for the hosted models:

```bash
pip install "litellm[proxy]"
litellm --config litellm_config.yaml --port 4000
```

Or with Compose, set both keys before starting:

```bash
export OPENROUTER_API_KEY=<your-openrouter-key>
export LITELLM_MASTER_KEY=<a-strong-random-key>
docker compose up -d
```

Enter the master key as the API key in the app. Without one, the Compose proxy starts but rejects every model request with a 401.

The local models expect Ollama at `http://localhost:11434`. Inside the `litellm` container that address is the container itself, so change `api_base` to reach Ollama on another host.

## What It Can Do

| Feature | Trigger |
| --- | --- |
| Next-step guidance | Automatically after an import, or `POST /api/session/{sid}/llm/run` |
| Patch strategy: patches to add or skip | Automatically after the guidance above, following an import |
| Predicted starting settings from past sessions | `GET /api/session/{sid}/predicted-settings` |
| Next settings to try | `POST /api/session/{sid}/next-settings` |
| Suggested patch list | `GET /api/session/{sid}/suggested-patches` |
| Gamut trade-off advice | `POST /api/session/{sid}/gamut/advise` |
| Summary of two sessions | `POST /api/report/compare/delta_summary` |
| Hardware fault recovery | `POST /api/session/{sid}/hardware/remediate` |

Guidance uses only the current step's readings:

- Grayscale ramps use the latest pass. Partial re-measurements are not blended with an older pass.
- White balance uses the latest gain and offset readings. Color Tuner uses the latest reading of each color.
- Before the first luminance reading, the luminance step uses the pre-calibration ramp.
- `llm/run`, `suggested-patches` and `next-settings` return `400` if the current step has no measurements.

## What Is Sent

Next-step guidance sends:

- summary scores: ΔE, gamma, PQ error and chroma
- the worst three patches
- the current step, mode, EOTF and target color space
- the TV profile's menu paths and control ranges
- TV settings you have entered
- short results from up to three earlier sessions for the same TV, plus its baseline

It leaves out the full list of per-patch readings. Other features send what they need for their task; `suggested-patches`, for example, sends per-patch errors.

With a hosted model, this data goes to that provider. Use a local model to keep it on your network.
