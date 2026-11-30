/**
 * HTTP client. The bearer token lives ONLY in memory (never localStorage/sessionStorage), so a
 * page reload means signing in again and an XSS payload cannot read a stored token.
 * The UI never makes authorization decisions: every request carries the token and the
 * backend + SQL executor decide what this user may see.
 */
import type { Me, ReportItem, Run } from "./types";

let token: string | null = null;
let onUnauthorized: (() => void) | null = null;

export function setToken(t: string | null) {
  token = t;
}
export function hasToken() {
  return token !== null;
}
export function setUnauthorizedHandler(fn: (() => void) | null) {
  onUnauthorized = fn;
}

export class ApiError extends Error {
  constructor(public status: number, message: string, public body?: unknown) {
    super(message);
  }
}

/** Plain-language messages for the states a user can actually hit. */
export function friendly(e: unknown): string {
  if (e instanceof ApiError) {
    if (e.status === 401) return "Your session has ended. Please sign in again.";
    if (e.status === 403) return e.message || "You don't have access to that.";
    if (e.status === 404) return "Not found, or not available to you.";
    if (e.status === 409) return "This conversation changed in another tab. Refresh and try again.";
    if (e.status === 429) return "You've reached your query limit for now. Please try again later.";
    if (e.status >= 500) return "The service had a problem. Please try again.";
    return e.message;
  }
  return "Network problem. Check your connection and try again.";
}

export function newKey(): string {
  return crypto.randomUUID();
}

async function call<T>(path: string, init: RequestInit = {}, idempotent = false): Promise<T> {
  const headers = new Headers(init.headers);
  if (token) headers.set("Authorization", `Bearer ${token}`);
  if (init.body) headers.set("Content-Type", "application/json");
  if (idempotent) headers.set("Idempotency-Key", newKey());
  const res = await fetch(path, { ...init, headers });
  if (res.status === 401 && token) {
    setToken(null);
    onUnauthorized?.();
  }
  const text = await res.text();
  let body: unknown = text;
  try {
    body = text ? JSON.parse(text) : null;
  } catch {
    /* HTML (reports) or plain text */
  }
  if (!res.ok) {
    const detail = (body as { detail?: string } | null)?.detail;
    throw new ApiError(res.status, typeof detail === "string" ? detail : res.statusText, body);
  }
  return body as T;
}

export const api = {
  /** Demo identity provider (development only; production uses Identity Center SSO). */
  async demoLogin(username: string): Promise<string> {
    const r = await call<{ access_token: string }>("/idp/token", {
      method: "POST",
      body: JSON.stringify({ username }),
    });
    return r.access_token;
  },
  me: () => call<Me>("/v1/me"),
  createConversation: () =>
    call<{ conversation_id: string; conversation_version: number }>("/v1/conversations", { method: "POST" }),
  ask: (conversationId: string, question: string, version: number) =>
    call<{ run_id: string; turn_id: string; conversation_version: number }>(
      `/v1/conversations/${conversationId}/turns`,
      { method: "POST", body: JSON.stringify({ question, conversation_version: version }) },
      true,
    ),
  undo: (conversationId: string, version: number) =>
    call<{ run_id: string; conversation_version: number }>(
      `/v1/conversations/${conversationId}/undo`,
      { method: "POST", body: JSON.stringify({ conversation_version: version }) },
      true,
    ),
  resume: (runId: string, answer: string, version: number) =>
    call<{ run_id: string; conversation_version: number }>(
      `/v1/runs/${runId}/resume`,
      { method: "POST", body: JSON.stringify({ answer, conversation_version: version }) },
      true,
    ),
  cancel: (runId: string) => call<{ cancel_requested: boolean }>(`/v1/runs/${runId}/cancel`, { method: "POST" }),
  run: (runId: string) => call<Run>(`/v1/runs/${runId}`),
  conversation: (id: string) => call<{ conversation_version: number }>(`/v1/conversations/${id}`),
  createReport: (resultIds: string[], title: string) =>
    call<{ report_id: string; state: string }>("/v1/reports", {
      method: "POST",
      body: JSON.stringify({ result_ids: resultIds, title }),
    }),
  reports: () => call<{ reports: ReportItem[] }>("/v1/reports"),
  reportHtml: (id: string) => call<string>(`/v1/reports/${id}`),
  decide: (id: string, approve: boolean, note: string) =>
    call<{ state: string }>(`/v1/reports/${id}/approval`, {
      method: "POST",
      body: JSON.stringify({ approve, note }),
    }),
  feedback: (turnId: string, rating: 1 | -1) =>
    call<{ feedback_id: string }>("/v1/feedback", {
      method: "POST",
      body: JSON.stringify({ turn_id: turnId, rating }),
    }),
  authHeader: () => (token ? { Authorization: `Bearer ${token}` } : ({} as Record<string, string>)),
};
