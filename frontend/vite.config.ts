import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";

// Dev: the API (single-process mode) serves /v1, /health and the demo login under /idp.
// Same-origin through the proxy, so the API needs no CORS.
const api = process.env.BI_AGENT_API ?? "http://127.0.0.1:8000";

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: { "/v1": api, "/idp": api, "/health": api },
  },
  // Vitest runs only the UI tests; the Vercel proxy tests use node:test (npm run test:proxy).
  test: { environment: "jsdom", globals: false, include: ["src/**/*.test.{ts,tsx}"] },
});
