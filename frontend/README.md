# Frontend

The React app for tv-calibration, built with Vite. The build goes to `../static/`, which the FastAPI server serves.

Start the server on port 8000 first (see [CONTRIBUTING.md](../CONTRIBUTING.md)), then:

```bash
npm ci
npm run dev
```

Vite runs on port 5173 and proxies API calls to port 8000.

| Command | Purpose |
| --- | --- |
| `npm run lint` | ESLint |
| `npm run test:unit` | Vitest unit tests |
| `npm run test:e2e` | Playwright tests; run `npx playwright install chromium` once first |
| `npm run build` | Rebuild `../static/`; commit the result |

| Path | Contents |
| --- | --- |
| `src/pages/` | One page per calibration step |
| `src/components/` | Cards and shared UI |
| `src/charts/` | Charts |
| `src/hooks/` | Session state and live updates |
| `src/api/client.js` | API calls |
