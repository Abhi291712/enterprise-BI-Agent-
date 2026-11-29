"""Statistical disclosure control (v1.2 §07, "Disclosure and indirect prompt injection").

Row-level security decides WHICH rows a user may see. This module decides whether an
aggregate is safe to SHOW: minimum group sizes, complementary suppression and
differencing checks across a principal's query history. Exact certified figures are
never noised; unsafe cells are suppressed instead.

`_population` is a conservative proxy for distinct customers (max daily distinct count
per group). Production needs privacy-aware distinct counts in the marts.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from bi_agent.contracts import AnalyticalRequest, FilterOp

MIN_GROUP = 10


@dataclass
class DisclosureOutcome:
    rows: list[dict]
    suppressed: int = 0
    refused: str | None = None
    notes: list[str] = field(default_factory=list)


def apply_min_group(rows: list[dict], population_key: str | None, exempt: bool = False) -> DisclosureOutcome:
    if population_key is None or exempt:
        return DisclosureOutcome([{k: v for k, v in r.items() if k != population_key} for r in rows])
    out, suppressed = [], 0
    by_period: dict[object, list[dict]] = {}
    for r in rows:
        r = dict(r)
        if (r.get(population_key) or 0) < MIN_GROUP:
            r["value"] = None
            r["suppressed"] = True
            suppressed += 1
        by_period.setdefault(r.get("period_start"), []).append(r)
        out.append(r)
    # Complementary suppression: one hidden cell among visible siblings can be recovered
    # from a published total, so hide the next-smallest sibling too.
    for group in by_period.values():
        hidden = [r for r in group if r.get("suppressed")]
        visible = sorted((r for r in group if not r.get("suppressed")), key=lambda r: r.get(population_key) or 0)
        if len(hidden) == 1 and visible and len(group) > 1:
            visible[0]["value"] = None
            visible[0]["suppressed"] = True
            suppressed += 1
    for r in out:
        r.pop(population_key, None)
    notes = [f"{suppressed} cell(s) suppressed: fewer than {MIN_GROUP} customers"] if suppressed else []
    return DisclosureOutcome(out, suppressed, notes=notes)


def _filter_key(req: AnalyticalRequest, skip: str) -> tuple:
    return tuple(sorted((f.dimension, f.op.value, tuple(sorted(f.values))) for f in req.filters
                        if f.dimension != skip))


def differencing_check(
    req: AnalyticalRequest,
    history: list[AnalyticalRequest],
    population_of: Callable[[AnalyticalRequest, str, set[str]], int],
) -> str | None:
    """Refuse when this request and an earlier one differ by a group smaller than MIN_GROUP.

    Example: "card revenue, all segments" then "card revenue excluding premium" reveals
    premium by subtraction. `population_of(req, dimension, values)` returns the customer
    population of `values` under the request's other filters.
    """
    for f in req.filters:
        if f.op == FilterOp.NOT_IN:
            pop = population_of(req, f.dimension, set(f.values))
            if pop < MIN_GROUP:
                return f"excluding {', '.join(f.values)} would reveal a group under {MIN_GROUP} customers"
    for prev in history:
        if (prev.metric_id, prev.start, prev.end_exclusive, prev.dimensions) != (
                req.metric_id, req.start, req.end_exclusive, req.dimensions):
            continue
        for dim in {f.dimension for f in req.filters} | {f.dimension for f in prev.filters}:
            if _filter_key(prev, dim) != _filter_key(req, dim):
                continue
            a, b = prev.filter_for(dim), req.filter_for(dim)
            if a is None or b is None or a.op != b.op or a.op != FilterOp.IN:
                continue
            diff = set(a.values) ^ set(b.values)
            if diff and population_of(req, dim, diff) < MIN_GROUP:
                return "this query and an earlier one differ by a group under the minimum size"
    return None
