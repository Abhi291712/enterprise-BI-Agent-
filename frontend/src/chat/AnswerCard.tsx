import { useState } from "react";
import type { Answer } from "../api/types";
import { Chart } from "./Chart";
import { ROUTE_LABEL, cell } from "./format";

export function AnswerCard({
  answer,
  onReport,
  onFeedback,
}: {
  answer: Answer;
  onReport?: (resultId: string) => void;
  onFeedback?: (rating: 1 | -1) => void;
}) {
  const [showEvidence, setShowEvidence] = useState(false);
  const [rated, setRated] = useState<1 | -1 | null>(null);
  const cols = answer.rows.length ? Object.keys(answer.rows[0]).filter((c) => c !== "suppressed") : [];
  const ev = answer.evidence;

  return (
    <article className="answer">
      <header className="answer-head">
        <span className={`badge ${answer.certified ? "badge-cert" : "badge-expl"}`}>
          {ROUTE_LABEL[answer.route] ?? answer.route}
        </span>
        {ev?.data_through && <span className="muted small">Data through {ev.data_through}</span>}
      </header>
      <p className="answer-text">{answer.text}</p>
      {answer.chart && answer.chart.type !== "table" && <Chart spec={answer.chart} rows={answer.rows} />}
      {answer.rows.length > 1 && (
        <table className="rows">
          <thead>
            <tr>{cols.map((c) => <th key={c}>{c.replace(/_/g, " ")}</th>)}</tr>
          </thead>
          <tbody>
            {answer.rows.slice(0, 50).map((r, i) => (
              <tr key={i} className={r.suppressed ? "suppressed" : undefined}>
                {cols.map((c) => <td key={c}>{cell(c, r[c])}</td>)}
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {answer.notes.length > 0 && (
        <ul className="notes">
          {answer.notes.map((n, i) => <li key={i}>{n}</li>)}
        </ul>
      )}
      <footer className="answer-foot">
        <button className="link" onClick={() => setShowEvidence((s) => !s)} aria-expanded={showEvidence}>
          {showEvidence ? "Hide evidence" : "Evidence"}
        </button>
        {onReport && answer.result_id && (
          <button className="link" onClick={() => onReport(answer.result_id!)}>Add to report</button>
        )}
        {onFeedback && (
          <span className="feedback" aria-label="Rate this answer">
            <button className={rated === 1 ? "on" : ""} disabled={rated !== null}
              onClick={() => { setRated(1); onFeedback(1); }} aria-label="Helpful">▲</button>
            <button className={rated === -1 ? "on" : ""} disabled={rated !== null}
              onClick={() => { setRated(-1); onFeedback(-1); }} aria-label="Not helpful">▼</button>
          </span>
        )}
      </footer>
      {showEvidence && ev && (
        <dl className="evidence">
          {ev.metric_id && (<><dt>Metric</dt><dd>{ev.metric_id} {ev.metric_version}</dd></>)}
          {ev.snapshot_id && (<><dt>Snapshot</dt><dd>{ev.snapshot_id}</dd></>)}
          <dt>Filters</dt>
          <dd>{ev.filters?.length ? ev.filters.map((f) => `${f.dimension} ${f.op} ${f.values.join(", ")}`).join("; ") : "none"}</dd>
          <dt>Query IDs</dt><dd className="mono">{ev.query_ids.join(", ") || "—"}</dd>
          {ev.llm_calls !== undefined && (<><dt>Model calls</dt><dd>{ev.llm_calls}</dd></>)}
        </dl>
      )}
    </article>
  );
}
