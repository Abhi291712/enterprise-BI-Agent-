/** Money arrives as decimal strings (never floats on the wire). Format for display only. */
export function toNumber(v: unknown): number | null {
  if (v === null || v === undefined || v === "") return null;
  const n = typeof v === "number" ? v : Number(v);
  return Number.isFinite(n) ? n : null;
}

export function money(v: unknown): string {
  const n = toNumber(v);
  if (n === null) return "—";
  const a = Math.abs(n);
  const sign = n < 0 ? "−" : "";
  if (a >= 1e9) return `${sign}$${(a / 1e9).toFixed(1)}B`;
  if (a >= 1e6) return `${sign}$${(a / 1e6).toFixed(1)}M`;
  if (a >= 1e3) return `${sign}$${(a / 1e3).toFixed(1)}K`;
  return `${sign}$${a.toFixed(2)}`;
}

export function cell(key: string, v: unknown): string {
  if (v === null || v === undefined) return "hidden";
  if (/value|change|revenue|loss|usd/i.test(key)) return money(v);
  if (/pct|share/i.test(key)) {
    const n = toNumber(v);
    return n === null ? String(v) : `${n.toFixed(1)}%`;
  }
  if (/rate/i.test(key)) {
    const n = toNumber(v);
    return n === null ? String(v) : `${(n * 100).toFixed(2)}%`;
  }
  return String(v);
}

export const ROUTE_LABEL: Record<string, string> = {
  certified: "Certified metric",
  diagnostic: "Measured contributors",
  exploratory: "Exploratory",
  historical: "Re-run of earlier result",
};
