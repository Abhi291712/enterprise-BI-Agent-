// Portfolio preview only. Never connect this demo login to a real banking environment.
const json = (status, error) => Response.json({ detail: error }, {
  status, headers: { "Cache-Control": "private, no-store" },
});

export async function proxy(request, env = process.env, send = fetch) {
  if (env.BI_AGENT_DEMO_ENABLED !== "true" || !env.BI_AGENT_API_ORIGIN)
    return json(503, "Synthetic demo backend is not configured.");

  let upstream;
  try {
    upstream = new URL(env.BI_AGENT_API_ORIGIN);
    if (upstream.protocol !== "https:" || upstream.username || upstream.password ||
        upstream.pathname !== "/" || upstream.search || upstream.hash)
      throw new Error("invalid origin");
  } catch {
    return json(503, "Invalid demo backend configuration.");
  }

  const incoming = new URL(request.url);
  // Accept both the original URL and the internal rewritten URL.
  let route = incoming.pathname.slice(1);
  if (route === "api/proxy") {
    const paths = incoming.searchParams.getAll("__bi_path");
    if (paths.length !== 1) return json(400, "Invalid route.");
    route = paths[0];
  }
  incoming.searchParams.delete("__bi_path");
  // Disallow encoded traversal, empty segments, and URL/host injection.
  const segments = route.split("/");
  if (!segments.every(s => /^[A-Za-z0-9_-][A-Za-z0-9_.-]*$/.test(s)))
    return json(404, "Unknown route.");
  const isApi = segments[0] === "v1" && segments.length >= 2;
  const isLogin = route === "idp/token" && request.method === "POST";
  const isHealth = route === "health" && request.method === "GET";
  if (!isApi && !isLogin && !isHealth) return json(404, "Unknown route.");
  if (!["GET", "POST", "PUT", "PATCH", "DELETE"].includes(request.method))
    return json(405, "Unsupported method.");
  if (isApi && !/^Bearer\s+\S+$/i.test(request.headers.get("authorization") || ""))
    return json(401, "Bearer token required.");

  upstream.pathname = "/" + route;
  upstream.search = incoming.search;
  const headers = new Headers();
  for (const name of ["authorization", "content-type", "accept", "idempotency-key", "last-event-id"]) {
    const value = request.headers.get(name);
    if (value) headers.set(name, value);
  }
  headers.set("cache-control", "no-store");
  try {
    const body = ["GET", "HEAD"].includes(request.method) ? undefined : await request.arrayBuffer();
    const response = await send(upstream, {
      method: request.method, headers, body: body?.byteLength ? body : undefined,
      redirect: "error", cache: "no-store", signal: request.signal,
    });
    const outgoing = new Headers({
      "Cache-Control": "private, no-store, no-transform",
      "X-Content-Type-Options": "nosniff",
    });
    const type = response.headers.get("content-type");
    if (type) outgoing.set("Content-Type", type);
    // Prevent direct navigation to a returned HTML report from running scripts.
    if (type && /html|svg|javascript|xml/i.test(type)) {
      outgoing.set("Content-Disposition", "attachment");
      outgoing.set("Content-Security-Policy", "default-src 'none'; sandbox");
    }
    for (const name of ["retry-after", "www-authenticate"]) {
      const value = response.headers.get(name);
      if (value) outgoing.set(name, value);
    }
    // Pass the body stream through; do not buffer or retry mutations.
    return new Response(response.body, { status: response.status, headers: outgoing });
  } catch {
    return json(502, "Demo backend unavailable.");
  }
}

// Vercel Node.js functions: one handler per HTTP method (Web Request/Response signature).
const handler = request => proxy(request);
export const GET = handler;
export const POST = handler;
export const PUT = handler;
export const PATCH = handler;
export const DELETE = handler;
export default { fetch: handler };
