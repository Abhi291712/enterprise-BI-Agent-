"""Statistical disclosure control (v1.2 §07, "Disclosure and indirect prompt injection").

Row-level security decides WHICH rows a user may see. This module decides whether an
aggregate is safe to SHOW: minimum group sizes, complementary suppression and
(with the executor) differencing checks across a principal's query history. Exact certified figures are
never noised; unsafe cells are suppressed instead.

`_population` is a conservative proxy for distinct customers (max daily distinct count
per group). Production needs privacy-aware distinct counts in the marts.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from bi_agent.semantic.compiler import MIN_GROUP  # noqa: E402  (single source of truth)


@dataclass
class DisclosureOutcome:
    rows: list[dict]
    suppressed: int = 0
    refused: str | None = None
    notes: list[str] = field(default_factory=list)


def apply_min_group(rows: list[dict], population_key: str | None, exempt: bool = False,
                    value_columns: tuple[str, ...] = ("value",)) -> DisclosureOutcome:
    """Suppress every value column of a row whose population is below MIN_GROUP.

    `population_key` must come from a TRUSTED source (the certified compiler or the
    executor's own population query) - never from model-written SQL.
    """
    if population_key is None or exempt:
        return DisclosureOutcome([{k: v for k, v in r.items() if k != population_key} for r in rows])
    out, suppressed = [], 0
    by_period: dict[object, list[dict]] = {}

    def hide(r: dict) -> None:
        for c in value_columns:
            if c in r:
                r[c] = None
        r["suppressed"] = True

    for r in rows:
        r = dict(r)
        if (r.get(population_key) or 0) < MIN_GROUP:
            hide(r)
            suppressed += 1
        by_period.setdefault(r.get("period_start"), []).append(r)
        out.append(r)
    # Complementary suppression: one hidden cell among visible siblings can be recovered
    # from a published total, so hide the next-smallest sibling too.
    for group in by_period.values():
        hidden = [r for r in group if r.get("suppressed")]
        visible = sorted((r for r in group if not r.get("suppressed")), key=lambda r: r.get(population_key) or 0)
        if len(hidden) == 1 and visible and len(group) > 1:
            hide(visible[0])
            suppressed += 1
    for r in out:
        r.pop(population_key, None)
    notes = [f"{suppressed} cell(s) suppressed: fewer than {MIN_GROUP} customers"] if suppressed else []
    return DisclosureOutcome(out, suppressed, notes=notes)


# v1.2.3: the differencing check is the executor's pairwise region-population probe
# (semantic.compiler.region_population_sql, used by ExecutorCore._reserve). It replaced the
# hand-written single-dimension and nested-period heuristics that used to live here.
