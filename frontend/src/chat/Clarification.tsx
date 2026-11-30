import type { Clarification as C } from "../api/types";

export function ClarificationCard({ c, onPick, disabled }: { c: C; onPick: (o: string) => void; disabled: boolean }) {
  return (
    <div className="clarify" role="group" aria-label="Clarification needed">
      <p>{c.question}</p>
      <div className="options">
        {c.options.map((o) => (
          <button key={o} onClick={() => onPick(o)} disabled={disabled}>{o}</button>
        ))}
      </div>
      <p className="muted small">Or type your own answer below.</p>
    </div>
  );
}
