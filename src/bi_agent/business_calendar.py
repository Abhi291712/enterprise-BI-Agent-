"""Deterministic business calendar service (v1.2 §04 "Context, time and entities").

Resolves relative time expressions against the DATA date (the latest published
snapshot watermark), not the wall clock: "this quarter" means the latest quarter the
warehouse has data for. Calendar quarters; a fiscal calendar plugs in by replacing
`quarter_bounds`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta

CALENDAR_VERSION = "v1"
US_BANK_HOLIDAYS_2026 = {
    date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 5, 25), date(2026, 6, 19),
    date(2026, 7, 3), date(2026, 9, 7), date(2026, 10, 12), date(2026, 11, 11), date(2026, 11, 26),
    date(2026, 12, 25),
}


@dataclass(frozen=True)
class Period:
    start: date
    end_exclusive: date
    granularity: str
    label: str


def quarter_of(d: date) -> tuple[int, int]:
    return d.year, (d.month - 1) // 3 + 1


def quarter_bounds(year: int, q: int) -> tuple[date, date]:
    start = date(year, 3 * q - 2, 1)
    end = date(year + 1, 1, 1) if q == 4 else date(year, 3 * q + 1, 1)
    return start, end


def shift_quarter(year: int, q: int, n: int) -> tuple[int, int]:
    idx = year * 4 + (q - 1) + n
    return idx // 4, idx % 4 + 1


def previous_working_day(d: date) -> date:
    d -= timedelta(days=1)
    while d.weekday() >= 5 or d in US_BANK_HOLIDAYS_2026:
        d -= timedelta(days=1)
    return d


def resolve(text: str, data_date: date) -> Period | None:
    """Resolve the first time expression in `text`. `data_date` = last day with data."""
    t = text.lower()
    y, q = quarter_of(data_date)

    m = re.search(r"\bq([1-4])\s*(?:fy)?\s*(20\d\d)?\b", t)
    if m:
        qq = int(m.group(1))
        yy = int(m.group(2)) if m.group(2) else y
        s, e = quarter_bounds(yy, qq)
        return Period(s, e, "quarter", f"Q{qq} {yy}")
    if re.search(r"\b(last|previous|prior) quarter\b", t):
        yy, qq = shift_quarter(y, q, -1)
        s, e = quarter_bounds(yy, qq)
        return Period(s, e, "quarter", f"Q{qq} {yy}")
    if re.search(r"\b(this|current|latest) quarter\b", t):
        s, e = quarter_bounds(y, q)
        return Period(s, e, "quarter", f"Q{q} {y}")
    m = re.search(r"\b(?:last|past) (six|6|three|3|twelve|12) months\b", t)
    if m:
        n = {"six": 6, "6": 6, "three": 3, "3": 3, "twelve": 12, "12": 12}[m.group(1)]
        end = date(data_date.year, data_date.month, 1) + timedelta(days=32)
        end = date(end.year, end.month, 1)
        mi = end.year * 12 + end.month - 1 - n
        return Period(date(mi // 12, mi % 12 + 1, 1), end, "month", f"last {n} months")
    if re.search(r"\b(ytd|year to date)\b", t):
        return Period(date(data_date.year, 1, 1), data_date + timedelta(days=1), "month", f"YTD {data_date.year}")
    if re.search(r"\blast month\b", t):
        first = date(data_date.year, data_date.month, 1)
        prev = first - timedelta(days=1)
        return Period(date(prev.year, prev.month, 1), first, "month", prev.strftime("%b %Y"))
    if re.search(r"\b(previous|last) working day\b", t):
        d = previous_working_day(data_date + timedelta(days=1))
        return Period(d, d + timedelta(days=1), "day", d.isoformat())
    m = re.search(r"\b(20\d\d)\b", t)
    if m:
        yy = int(m.group(1))
        return Period(date(yy, 1, 1), date(yy + 1, 1, 1), "quarter", str(yy))
    return None


def previous_period(start: date, end_exclusive: date) -> tuple[date, date]:
    """The equal-length period immediately before (quarter-aligned when possible)."""
    if start.day == 1 and (start.month - 1) % 3 == 0:
        y, q = quarter_of(start)
        s2, e2 = quarter_bounds(*shift_quarter(y, q, -1))
        if (end_exclusive - start).days <= 92:
            return s2, e2
    length = end_exclusive - start
    return start - length, start


def same_period_last_year(start: date, end_exclusive: date) -> tuple[date, date]:
    return start.replace(year=start.year - 1), end_exclusive.replace(year=end_exclusive.year - 1)
