"""Deterministic analytics, charts and faithful narration (v1.2 §09, §11).

All arithmetic uses Decimal. The narrative is a template filled with validated numbers;
a model may re-phrase it, but `verify_numbers` rejects any rewrite that introduces a
number not present in the facts, and the template is used instead.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

PCT = Decimal("0.1")


def money(v: Decimal | float | None) -> str:
    if v is None:
        return "suppressed"
    d = Decimal(str(v))
    sign = "−" if d < 0 else ""
    d = abs(d)
    if d >= 1_000_000:
        return f"{sign}${(d / Decimal(1_000_000)).quantize(PCT, ROUND_HALF_UP)}M"
    if d >= 1_000:
        return f"{sign}${(d / Decimal(1_000)).quantize(PCT, ROUND_HALF_UP)}K"
    return f"{sign}${d.quantize(Decimal('0.01'), ROUND_HALF_UP)}"


def pct(v: Decimal) -> str:
    sign = "−" if v < 0 else ""
    return f"{sign}{abs(v).quantize(PCT, ROUND_HALF_UP)}%"


def ratio_pct(v: float | Decimal | None) -> str:
    if v is None:
        return "suppressed"
    return f"{(Decimal(str(v)) * 100).quantize(Decimal('0.01'), ROUND_HALF_UP)}%"


def fmt(v, unit: str) -> str:
    return ratio_pct(v) if unit == "ratio" else money(v)


@dataclass
class Contribution:
    component: str
    change: Decimal
    share_pct: Decimal


@dataclass
class Decomposition:
    base_before: Decimal
    base_after: Decimal
    change: Decimal
    change_pct: Decimal
    contributions: list[Contribution] = field(default_factory=list)
    reconciled: bool = True


def decompose(before: Decimal, after: Decimal, components: dict[str, tuple[Decimal, Decimal]]) -> Decomposition:
    change = after - before
    change_pct = (change / before * 100) if before else Decimal(0)
    contribs = []
    total = Decimal(0)
    for name, (b, a) in components.items():
        delta = a - b
        total += delta
        share = (delta / change * 100) if change else Decimal(0)
        contribs.append(Contribution(name, delta, share))
    contribs.sort(key=lambda c: c.change)
    return Decomposition(before, after, change, change_pct, contribs, reconciled=(total == change))


def choose_chart(columns: list[str], rows: list[dict], requested: str | None, parts_of_whole: bool) -> dict:
    """Chart selection rules; invalid requests fall back with a reason."""
    dims = [c for c in columns if c not in ("value", "period_start", "suppressed")]
    periods = {r.get("period_start") for r in rows}
    note = None
    if requested == "pie":
        neg = any(Decimal(str(r.get("value") or 0)) < 0 for r in rows)
        if not parts_of_whole or neg or len(rows) > 6 or len(periods) > 1:
            note = "A pie chart only fits up to six non-negative parts of one total; showing a bar chart instead."
            requested = "bar"
    chart = requested
    if chart is None:
        if len(rows) <= 1:
            chart = "kpi"
        elif len(periods) > 2 and not dims:
            chart = "line"
        else:
            chart = "bar"
    return {"type": chart, "x": dims[0] if dims else "period_start",
            "series": dims[1] if len(dims) > 1 else ("period_start" if dims and len(periods) > 1 else None),
            "y": "value", "note": note}


NUM = re.compile(r"[−-]?\$?\d[\d,]*(?:\.\d+)?[MK%]?")


def verify_numbers(text: str, allowed: set[str]) -> bool:
    """Every number-like token in `text` must appear verbatim in `allowed` (or be a year/quarter)."""
    for tok in NUM.findall(text):
        clean = tok.replace(",", "")
        if re.fullmatch(r"20\d\d", clean) or re.fullmatch(r"[1-4]", clean):
            continue
        if tok not in allowed and clean not in allowed:
            return False
    return True


def numbers_in(text: str) -> set[str]:
    return set(NUM.findall(text))
