import type { Me } from "../api/types";

/** Suggested questions by role. Cosmetic only: access is enforced by the backend. */
export function startersFor(me: Me): string[] {
  const roles = new Set(me.roles);
  if (roles.has("fraud_analyst")) {
    // Case-scoped questions (case_fraud_loss) are served by the API but not by the offline demo model.
    return ["Fraud losses by state for Q3 2026", "Fraud losses by product for Q3 2026"];
  }
  if (roles.has("risk_manager")) {
    return ["Delinquency rate by state for Q3 2026", "Fraud losses by product for Q3 2026"];
  }
  const states = me.allowed_states;
  const state = !states || states.includes("CA") ? "CA" : states[0];
  const name = { CA: "California", NV: "Nevada", AZ: "Arizona" }[state] ?? state;
  return [
    `What was card revenue in ${name} for Q3 2026?`,
    "Card revenue by state for Q3 2026",
    `Why did ${name} card revenue drop in Q3 2026?`,
  ];
}

/** A removable filter chip becomes a closed, typed instruction the backend already understands. */
const CLEAR_WORD: Record<string, string> = {
  state_code: "state",
  customer_segment: "segment",
  product: "product",
  sales_region: "region",
};

export function removeChipQuestion(dimension: string | undefined): string | null {
  const w = dimension ? CLEAR_WORD[dimension] : undefined;
  return w ? `Remove the ${w} filter` : null;
}
