import type { ChartSpec } from "../api/types";
import { cell, money, toNumber } from "./format";

const W = 560;
const H = 220;
const PAD = { l: 64, r: 12, t: 12, b: 36 };

/** Dependency-free SVG charts for the chart types the backend emits (kpi, bar, line). */
export function Chart({ spec, rows }: { spec: ChartSpec; rows: Record<string, unknown>[] }) {
  const x = spec.x ?? "period_start";
  const y = spec.y ?? "value";
  if (!rows.length) return null;

  if (spec.type === "kpi" && rows.length === 1) {
    return (
      <div className="kpi" aria-label="Key figure">
        {money(rows[0][y])}
      </div>
    );
  }

  const pts = rows.map((r) => ({ label: String(r[x] ?? ""), v: toNumber(r[y]), hidden: r[y] == null }));
  const vals = pts.map((p) => p.v ?? 0);
  const max = Math.max(0, ...vals);
  const min = Math.min(0, ...vals);
  const span = max - min || 1;
  const iw = W - PAD.l - PAD.r;
  const ih = H - PAD.t - PAD.b;
  const yOf = (v: number) => PAD.t + ((max - v) / span) * ih;
  const step = iw / pts.length;
  const zero = yOf(0);

  return (
    <svg className="chart" viewBox={`0 0 ${W} ${H}`} role="img" aria-label={`${spec.type} chart of ${y} by ${x}`}>
      <line x1={PAD.l} x2={W - PAD.r} y1={zero} y2={zero} className="axis" />
      <text x={PAD.l - 6} y={yOf(max) + 4} textAnchor="end" className="tick">{money(max)}</text>
      {min < 0 && <text x={PAD.l - 6} y={yOf(min) + 4} textAnchor="end" className="tick">{money(min)}</text>}
      {spec.type === "line" ? (
        <polyline
          fill="none"
          className="line"
          points={pts.map((p, i) => `${PAD.l + step * (i + 0.5)},${yOf(p.v ?? 0)}`).join(" ")}
        />
      ) : (
        pts.map((p, i) => {
          const v = p.v ?? 0;
          const top = Math.min(yOf(v), zero);
          return (
            <g key={i}>
              <title>{`${p.label}: ${p.hidden ? "hidden (small group)" : cell(y, p.v)}`}</title>
              <rect
                x={PAD.l + step * i + step * 0.15}
                width={step * 0.7}
                y={top}
                height={Math.max(1, Math.abs(yOf(v) - zero))}
                className={p.hidden ? "bar hidden" : v < 0 ? "bar neg" : "bar"}
              />
            </g>
          );
        })
      )}
      {pts.map((p, i) => (
        <text key={i} x={PAD.l + step * (i + 0.5)} y={H - 14} textAnchor="middle" className="tick">
          {p.label.length > 14 ? p.label.slice(0, 13) + "…" : p.label}
        </text>
      ))}
    </svg>
  );
}
