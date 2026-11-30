# Bank analytics assistant: React UI

Vite + React + TypeScript. No UI framework or chart library: the charts are small SVG components.

## Run locally

```bash
# terminal 1, from the repo root: API in single-process mode (serves the demo login under /idp)
uvicorn bi_agent.api.main:app --port 8000
# terminal 2
cd frontend && npm install && npm run dev      # http://localhost:5173
```

With Docker Compose, the `ui` service serves the built app from nginx at http://localhost:8080. Nginx also
proxies `/v1` to the API and `/idp` to the demo IdP, so the browser only ever talks to one origin. The API
therefore needs no CORS settings.

## Security model

- **Sign-in (authentication) happens here. Authorization never does.** The UI sends the bearer token on
  every request. The API and the SQL executor decide what data the user may see. Role-based starter
  questions and the approver inbox are for display only, and the server enforces every rule again.
- **The token is kept in memory only**, never in localStorage or sessionStorage. Reloading the page means
  signing in again, and a script injected into the page cannot read a stored token. A `401` response sends
  the user back to sign-in.
- **The demo sign-in is development-only.** The IdP refuses to start when `BI_AGENT_ENV=production`.
  Production replaces the login page with an IAM Identity Center SSO redirect (OIDC authorization code with
  PKCE). That redirect is **not implemented**.
- **Reports render in a sandboxed iframe** (`sandbox=""`, `srcdoc`), so no script inside a report can run.
- **nginx sends a strict CSP**: `default-src 'self'`, no inline scripts, `frame-ancestors 'none'`.
- **Live progress** uses server-sent events over `fetch`, because `EventSource` cannot send the
  `Authorization` header. A dropped stream resumes with `Last-Event-ID`.

## Tests

- `npm test` (Vitest): SSE parser, formatting, chip-to-instruction mapping, the answer card, sign-in (the
  token is never persisted) and session expiry.
- `python scripts/ui_smoke.py <url>` (Playwright, real browser): sign-in, certified answer, diagnostic chart,
  out-of-scope refusal, evidence, report creation, second-person approval, clarification buttons and chip
  removal.
