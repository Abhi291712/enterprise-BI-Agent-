# Vercel preview deployment (synthetic data only)

The existing Vite + React + TypeScript UI is retained. No Next.js migration is needed.
This branch adds a Vercel same-origin proxy so the existing /v1, /idp/token and /health calls
can reach the existing FastAPI demo without changing the browser's API client.

## Deploy
1. Import the GitHub repository in Vercel and set Root Directory to `frontend`.
2. Select Vite; use Node.js 22 (a current 22.x release) or 24. Install with npm; build with
   `npm run build`; output directory `dist`.
3. Deploy this branch as a protected preview, not a production banking deployment.
4. Run the existing synthetic-only backend in a separately hosted, access-controlled HTTPS
   environment. Use the single-process demo API or a gateway exposing the same /v1,
   /idp/token and /health endpoints. Do not expose the private executor.
5. Configure preview-only server-side environment variables:
   - `BI_AGENT_API_ORIGIN=https://your-demo-api.example.com` (origin only, no path)
   - `BI_AGENT_DEMO_ENABLED=true` (only after confirming all data is synthetic)
6. Redeploy and test login, certified query, exploratory query, refused query, report approval,
   SSE reconnect and token expiration. The UI can build without the backend, but API calls
   return 503 until explicitly enabled.

## Security / limitations
The demo IdP accepts demo usernames, not real authentication. Keep Vercel deployment
protection enabled and restrict/rate-limit access at the backend as well. Do not point this
proxy at real bank data, production credentials, or an internal executor. Enterprise SSO
and production network/identity integration remain unimplemented.

The proxy passes bearer tokens and SSE resume/idempotency headers, disables caching, refuses
redirects, validates the fixed upstream origin and limits routes. It does not authorize SQL;
all authorization stays with the existing API and isolated executor. Streaming is limited
by the Vercel function's 60-second duration and plan/platform limits; check reconnect with
Last-Event-ID. No automatic retries of mutations. Check upstream logs and configure abuse
protection and monitoring before sharing a preview. The proxy does not forward the client IP, so
backend rate limits see Vercel's address: rate-limit per demo user (bearer token) on the backend,
and rely on Vercel deployment protection for who can reach the page at all.

The demo backend must run in development mode (`BI_AGENT_ENV` unset): production mode refuses to
start the demo IdP by design. Single-process mode keeps the executor in the same process as the
API, so it demonstrates the features, not the isolation.

## Validate locally
```sh
cd frontend
npm ci
npm run build
npm test            # UI tests (Vitest) + proxy tests (node:test)
npm run test:proxy  # proxy tests only
```
If a lockfile is unavailable, use npm install instead of npm ci. Use the existing
README for local FastAPI/Vite or Docker Compose. Vercel deployment, real backend connectivity,
SSE end-to-end and browser smoke tests must be verified separately.
