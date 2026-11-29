"""Canonical contracts shared by every layer (v1.2, Section 13).

One analytical request format is used end to end: by the context resolver, the
semantic compiler, the SQL gateway, the cache key and the audit ledger. The LLM may
only *propose* changes to it through the closed set of typed operations below;
deterministic code applies them.
"""

from __future__ import annotations

import re
from datetime import date
from enum import Enum
from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# --------------------------------------------------------------------------- request


class FilterOp(str, Enum):
    IN = "in"
    NOT_IN = "not_in"


class Filter(Strict):
    dimension: str
    op: FilterOp
    values: tuple[str, ...] = Field(min_length=1)

    @field_validator("values")
    @classmethod
    def _dedupe(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        seen: list[str] = []
        for x in v:
            if x not in seen:
                seen.append(x)
        return tuple(seen)


class Ranking(Strict):
    order: Literal["desc", "asc"] = "desc"
    limit: int = Field(ge=1, le=100)


class Comparison(Strict):
    """A second period evaluated with the same metric, filters and grouping."""

    start: date
    end_exclusive: date
    label: str = "comparison"


class Route(str, Enum):
    CERTIFIED = "certified"
    EXPLORATORY = "exploratory"
    DIAGNOSTIC = "diagnostic"
    REPORT = "report"


class AnalyticalRequest(Strict):
    request_id: str
    domain: str
    metric_id: str
    metric_version: str
    dimensions: tuple[str, ...] = ()
    filters: tuple[Filter, ...] = ()
    start: date
    end_exclusive: date
    time_granularity: Literal["day", "month", "quarter", "year"] = "quarter"
    currency: Literal["USD"] = "USD"
    calendar_version: str = "v1"
    snapshot_id: str
    comparison: Comparison | None = None
    ranking: Ranking | None = None
    route: Route = Route.CERTIFIED
    case_id: str | None = None  # fraud investigation path only

    @field_validator("case_id")
    @classmethod
    def _case_format(cls, v: str | None) -> str | None:
        if v is not None and not re.fullmatch(r"CASE-\d{1,10}", v):
            raise ValueError("case_id must look like CASE-1234")
        return v

    @model_validator(mode="after")
    def _check(self) -> "AnalyticalRequest":
        if self.end_exclusive <= self.start:
            raise ValueError("end_exclusive must be after start")
        dims = [f.dimension for f in self.filters]
        if len(dims) != len(set(dims)):
            raise ValueError("at most one filter per dimension")
        if len(self.dimensions) != len(set(self.dimensions)):
            raise ValueError("duplicate grouping dimension")
        return self

    def filter_for(self, dimension: str) -> Filter | None:
        return next((f for f in self.filters if f.dimension == dimension), None)


# --------------------------------------------------------------------- context change
#
# The closed set of operations the LLM may propose (v1.2 §13.3). Each is a
# discriminated union member; unknown fields are rejected by `extra="forbid"`.


class AddValue(Strict):
    """Add values to an EXISTING filter. Inherits that filter's operator."""

    action: Literal["add_value"]
    dimension: str
    values: tuple[str, ...] = Field(min_length=1)


class RemoveValue(Strict):
    action: Literal["remove_value"]
    dimension: str
    values: tuple[str, ...] = Field(min_length=1)


class SetFilter(Strict):
    action: Literal["set"]
    dimension: str
    op: FilterOp
    values: tuple[str, ...] = Field(min_length=1)


class SetPeriod(Strict):
    action: Literal["set_period"]
    start: date
    end_exclusive: date
    time_granularity: Literal["day", "month", "quarter", "year"] | None = None


class ClearFilter(Strict):
    action: Literal["clear"]
    dimension: str


class SetGroupBy(Strict):
    action: Literal["set_group_by"]
    dimensions: tuple[str, ...]


class AddComparison(Strict):
    action: Literal["add_comparison"]
    start: date
    end_exclusive: date
    label: str = "comparison"


class SetRanking(Strict):
    action: Literal["set_ranking"]
    order: Literal["desc", "asc"] = "desc"
    limit: int = Field(ge=1, le=100)


class VizOnly(Strict):
    action: Literal["viz_only"]
    chart: Literal["bar", "line", "table", "pie"]


Change = Annotated[
    Union[AddValue, RemoveValue, SetFilter, SetPeriod, ClearFilter, SetGroupBy, AddComparison, SetRanking,
          VizOnly],
    Field(discriminator="action"),
]


class ConversationIntent(str, Enum):
    NEW_QUESTION = "new_question"
    REFINE = "refine"
    VIZ_ONLY = "viz_only"
    HISTORICAL_REFERENCE = "historical_reference"
    TOPIC_SWITCH = "topic_switch"
    DIAGNOSE = "diagnose"
    REPORT = "report"
    CLARIFY_ANSWER = "clarify_answer"


class ContextChangeProposal(Strict):
    """What the model returns for a follow-up turn. Never trusted as-is."""

    intent: ConversationIntent
    base_request_id: str | None = None
    changes: tuple[Change, ...] = ()
    referenced_turn: int | None = None  # "show me the first comparison again" -> turn index
    new_metric_id: str | None = None    # topic switch / new question
    question_needs: tuple[str, ...] = ()  # ambiguity markers the model noticed, e.g. "combine_or_split"


class ProposalRejected(ValueError):
    """Raised when a proposal fails deterministic validation; message is user-safe."""
