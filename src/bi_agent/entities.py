"""Entity resolution: business terms -> governed canonical values (v1.2 §04).

Never assumes user text matches a database value. Terms resolve through a governed
synonym dictionary to canonical identifiers; vague terms ("northern California",
"downtown branches") are reported as ambiguous so the workflow asks instead of guessing.
Sensitive identities are never embedded in a vector index.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

STATE_NAMES = {
    "california": "CA", "texas": "TX", "nevada": "NV", "arizona": "AZ", "new york": "NY", "florida": "FL",
}
STATE_CODES = set(STATE_NAMES.values())
SEGMENT_SYNONYMS = {
    "premium": "premium", "affluent": "affluent", "mass market": "mass", "mass": "mass",
    "small business": "small_business", "small-business": "small_business",
}
PRODUCT_SYNONYMS = {
    "cash rewards": "Cash Rewards Card", "travel card": "Travel Card", "business card": "Business Card",
    "auto loan": "Auto Loan", "auto loans": "Auto Loan", "mortgage": "Mortgage", "mortgages": "Mortgage",
    "commercial term loan": "Commercial Term Loan",
}
LINE_SYNONYMS = {"commercial loans": "commercial", "commercial": "commercial", "consumer loans": "consumer",
                 "consumer": "consumer"}
SALES_REGIONS = {"west": "West", "central": "Central", "east": "East"}
AMBIGUOUS = {
    "northern california": "Northern California is not a governed region; choose California or a sales region",
    "southern california": "Southern California is not a governed region; choose California or a sales region",
    "downtown": "Branch neighborhoods are not governed; choose a state or branch",
    "recently acquired": "\"Recently acquired\" has no certified definition; choose a period or segment",
}


@dataclass
class EntityMatch:
    dimension: str
    value: str
    text: str
    start: int


@dataclass
class Resolution:
    matches: list[EntityMatch] = field(default_factory=list)
    ambiguous: list[str] = field(default_factory=list)

    def values(self, dimension: str) -> list[str]:
        out: list[str] = []
        for m in sorted(self.matches, key=lambda m: m.start):
            if m.dimension == dimension and m.value not in out:
                out.append(m.value)
        return out


def resolve_entities(text: str) -> Resolution:
    t = text.lower()
    res = Resolution()
    taken: list[tuple[int, int]] = []

    def free(a: int, b: int) -> bool:
        return all(b <= x or a >= y for x, y in taken)

    for phrase, why in AMBIGUOUS.items():
        for m in re.finditer(rf"\b{re.escape(phrase)}\b", t):
            res.ambiguous.append(why)
            taken.append(m.span())

    def scan(table: dict[str, str], dim: str) -> None:
        for phrase in sorted(table, key=len, reverse=True):
            for m in re.finditer(rf"\b{re.escape(phrase)}\b", t):
                if free(*m.span()):
                    res.matches.append(EntityMatch(dim, table[phrase], phrase, m.start()))
                    taken.append(m.span())

    scan(PRODUCT_SYNONYMS, "product")
    scan(LINE_SYNONYMS, "product_line")
    scan(STATE_NAMES, "state_code")
    scan(SEGMENT_SYNONYMS, "customer_segment")
    for m in re.finditer(r"\b([A-Z]{2})\b", text):
        if m.group(1) in STATE_CODES and free(*m.span()):
            res.matches.append(EntityMatch("state_code", m.group(1), m.group(1), m.start()))
            taken.append(m.span())
    for m in re.finditer(r"\b(west|central|east)(?:ern)?\b(?= region| sales region)", t):
        if free(*m.span()):
            res.matches.append(EntityMatch("sales_region", SALES_REGIONS[m.group(1)], m.group(0), m.start()))
            taken.append(m.span())
    return res
