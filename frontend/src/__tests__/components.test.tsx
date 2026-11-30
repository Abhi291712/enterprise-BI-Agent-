import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import App from "../App";
import { AnswerCard } from "../chat/AnswerCard";
import type { Answer } from "../api/types";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

const answer: Answer = {
  text: "NV net card revenue by segment.",
  route: "certified",
  certified: true,
  rows: [
    { customer_segment: "mass", value: "900000.00" },
    { customer_segment: "premium", value: null, suppressed: true },
  ],
  chart: { type: "bar", x: "customer_segment", y: "value" },
  notes: ["1 group hidden because it has fewer than 10 customers."],
  active_context: [],
  evidence: { query_ids: ["q_1"], metric_id: "net_card_revenue", metric_version: "v3", snapshot_id: "v2026q3_1",
    data_through: "2026-09-30", filters: [] },
  result_id: "res_1",
};

describe("AnswerCard", () => {
  it("shows the certified badge, hidden cells and evidence on demand", () => {
    render(<AnswerCard answer={answer} />);
    expect(screen.getByText("Certified metric")).toBeTruthy();
    expect(screen.getByText("hidden")).toBeTruthy();
    expect(screen.getByText(/fewer than 10 customers/)).toBeTruthy();
    expect(screen.queryByText("q_1")).toBeNull();
    fireEvent.click(screen.getByText("Evidence"));
    expect(screen.getByText("q_1")).toBeTruthy();
  });
});

describe("sign-in", () => {
  it("signs in through the IdP, loads /v1/me and never persists the token", async () => {
    const calls: string[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      calls.push(`${init?.method ?? "GET"} ${url} ${new Headers(init?.headers).get("Authorization") ?? ""}`);
      const json = (b: unknown) => new Response(JSON.stringify(b), { status: 200 });
      if (url === "/idp/token") return json({ access_token: "tok-123" });
      if (url === "/v1/me") return json({ user_id: "cfo@bank.example", roles: ["cfo"], approver: true,
        allowed_states: null, allowed_products: null, fraud_cases: [], permission_version: 1 });
      if (url === "/v1/conversations") return new Response(JSON.stringify({ conversation_id: "c1", conversation_version: 0 }), { status: 201 });
      return new Response("{}", { status: 404 });
    });
    render(<App />);
    fireEvent.click(screen.getByText("Chief Financial Officer"));
    await waitFor(() => expect(screen.getByText(/cfo@bank.example/)).toBeTruthy());
    expect(calls).toContain("GET /v1/me Bearer tok-123");
    expect(JSON.stringify({ ...localStorage })).not.toContain("tok-123");
    expect(JSON.stringify({ ...sessionStorage })).not.toContain("tok-123");
  });

  it("returns to sign-in when the API says the session ended", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url === "/idp/token") return new Response(JSON.stringify({ access_token: "t" }), { status: 200 });
      if (url === "/v1/me") return new Response(JSON.stringify({ user_id: "u", roles: ["cfo"], approver: false,
        allowed_states: null, allowed_products: null, fraud_cases: [], permission_version: 1 }), { status: 200 });
      return new Response(JSON.stringify({ detail: "expired" }), { status: 401 });
    });
    render(<App />);
    fireEvent.click(screen.getByText("Chief Financial Officer"));
    await waitFor(() => expect(screen.getByText(/Your session ended/)).toBeTruthy());
  });
});
