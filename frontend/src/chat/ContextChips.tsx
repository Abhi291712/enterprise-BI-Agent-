import type { Chip } from "../api/types";
import { removeChipQuestion } from "./starters";

export function ContextChips({
  chips,
  onRemove,
  onUndo,
  disabled,
}: {
  chips: Chip[];
  onRemove: (question: string) => void;
  onUndo: () => void;
  disabled: boolean;
}) {
  if (!chips.length) return null;
  return (
    <div className="chips" aria-label="Active context">
      {chips.map((c, i) => {
        const q = c.removable ? removeChipQuestion(c.dimension) : null;
        return (
          <span key={`${c.kind}-${c.label}-${i}`} className={`chip chip-${c.kind}`}>
            <span className="chip-kind">{c.kind}</span> {c.label}
            {q && (
              <button
                className="chip-x"
                aria-label={`Remove ${c.label}`}
                onClick={() => onRemove(q)}
                disabled={disabled}
              >
                ×
              </button>
            )}
          </span>
        );
      })}
      <button className="link" onClick={onUndo} disabled={disabled}>
        Undo last change
      </button>
    </div>
  );
}
