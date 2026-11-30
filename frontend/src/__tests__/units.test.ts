import { describe, expect, it } from "vitest";
import { parseSse } from "../api/sse";
import { cell, money } from "../chat/format";
import { removeChipQuestion, startersFor } from "../chat/starters";

describe("SSE parser", () => {
  it("parses complete events and keeps the partial remainder", () => {
    const { events, rest } = parseSse('id: 1\nevent: turn.accepted\ndata: {"a":1}\n\nid: 2\nevent: query.run');
    expect(events).toEqual([{ id: "1", event: "turn.accepted", data: '{"a":1}' }]);
    expect(rest).toBe("id: 2\nevent: query.run");
  });
  it("ignores comments and handles CRLF and multi-line data", () => {
    const { events } = parseSse(": ping\r\n\r\nevent: x\r\ndata: a\r\ndata: b\r\n\r\n");
    expect(events).toEqual([{ event: "x", data: "a\nb" }]);
  });
});

describe("formatting", () => {
  it("formats decimal strings without float surprises and shows hidden cells", () => {
    expect(money("17600000.00")).toBe("$17.6M");
    expect(money("-1200000.00")).toBe("−$1.2M");
    expect(cell("value", null)).toBe("hidden");
    expect(cell("share_pct", "33.333")).toBe("33.3%");
  });
});

describe("chips and starters", () => {
  it("maps a removable chip to a closed instruction", () => {
    expect(removeChipQuestion("state_code")).toBe("Remove the state filter");
    expect(removeChipQuestion("metric")).toBeNull();
  });
  it("suggests questions within the user's scope (cosmetic only)", () => {
    const me = { user_id: "x", roles: ["regional_manager"], approver: false, allowed_states: ["NV"],
      allowed_products: null, fraud_cases: [], permission_version: 1 };
    expect(startersFor(me)[0]).toContain("Nevada");
  });
});
