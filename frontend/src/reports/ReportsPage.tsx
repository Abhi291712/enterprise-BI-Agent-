import { useCallback, useEffect, useState } from "react";
import { api, friendly } from "../api/client";
import type { Me, ReportItem } from "../api/types";

const RELATION: Record<ReportItem["relation"], string> = {
  mine: "Requested by you",
  to_review: "Waiting for your review",
  decided: "Decided by you",
};

export function ReportsPage({ me }: { me: Me }) {
  const [items, setItems] = useState<ReportItem[]>([]);
  const [open, setOpen] = useState<{ id: string; html: string } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [note, setNote] = useState("");

  const load = useCallback(() => {
    api.reports().then((r) => setItems(r.reports)).catch((e) => setError(friendly(e)));
  }, []);
  useEffect(load, [load]);

  async function view(id: string) {
    setError(null);
    try {
      setOpen({ id, html: await api.reportHtml(id) });
    } catch (e) {
      setError(friendly(e));
    }
  }

  async function decide(id: string, approve: boolean) {
    try {
      await api.decide(id, approve, note);
      setNote("");
      setOpen(null);
      load();
    } catch (e) {
      setError(friendly(e));
    }
  }

  const current = open && items.find((i) => i.report_id === open.id);
  return (
    <section className="reports">
      {me.approver && <p className="muted">As an approver you see drafts from others that fall within your access.</p>}
      {error && <p className="banner error" role="alert">{error}</p>}
      {items.length === 0 && <p className="muted">No reports yet. Add answers to a report from the chat.</p>}
      <ul className="report-list">
        {items.map((r) => (
          <li key={r.report_id}>
            <button className="report-row" onClick={() => view(r.report_id)}>
              <span>{r.title}</span>
              <span className={`state state-${r.state}`}>{r.state}</span>
              <span className="muted small">{RELATION[r.relation]}</span>
            </button>
          </li>
        ))}
      </ul>
      {open && (
        <div className="report-view">
          {/* Server-rendered HTML in a sandboxed frame: no scripts, no same-origin access. */}
          <iframe title="Report preview" sandbox="" srcDoc={open.html} />
          {current?.relation === "to_review" && (
            <div className="decide">
              <input aria-label="Decision note" placeholder="Note (optional)" value={note}
                onChange={(e) => setNote(e.target.value)} maxLength={300} />
              <button onClick={() => decide(open.id, true)}>Approve</button>
              <button className="danger" onClick={() => decide(open.id, false)}>Reject</button>
            </div>
          )}
          <button className="link" onClick={() => setOpen(null)}>Close</button>
        </div>
      )}
    </section>
  );
}
