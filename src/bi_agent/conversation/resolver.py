"""Deterministic context resolution (v1.2 §13).

The model proposes; this module disposes. It applies a ContextChangeProposal to the
last SUCCESSFUL analytical request using the closed operation set, and decides when
to ask instead of guessing:
- adding a filter value on a dimension the result is not grouped by -> "combined or side by side?"
- a topic switch that drops a scope-defining filter (state, region, product line) -> confirm
- an ambiguous business term -> clarify
It never lets a proposal touch identity, permissions, snapshot selection or case scope.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date

from bi_agent import business_calendar as cal
from bi_agent.contracts import (
    AddComparison,
    AddValue,
    AnalyticalRequest,
    ClearFilter,
    Comparison,
    ContextChangeProposal,
    ConversationIntent,
    Filter,
    ProposalRejected,
    Ranking,
    RemoveValue,
    Route,
    SetFilter,
    SetGroupBy,
    SetPeriod,
    SetRanking,
    VizOnly,
)
from bi_agent.semantic.registry import METRICS

SCOPE_DIMENSIONS = {"state_code", "sales_region", "product_line"}


@dataclass
class ContextDiff:
    added: list[dict] = field(default_factory=list)
    removed: list[dict] = field(default_factory=list)
    modified: list[dict] = field(default_factory=list)
    dimensions_before: list[str] = field(default_factory=list)
    dimensions_after: list[str] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not (self.added or self.removed or self.modified or self.dimensions_before != self.dimensions_after)

    def as_event(self) -> dict:
        return {"added": self.added, "removed": self.removed, "modified": self.modified,
                "dimensions": {"before": self.dimensions_before, "after": self.dimensions_after}}


@dataclass
class Clarification:
    question: str
    options: list[str]
    kind: str


@dataclass
class ResolveOutcome:
    request: AnalyticalRequest | None = None
    diff: ContextDiff = field(default_factory=ContextDiff)
    clarification: Clarification | None = None
    viz: str | None = None
    notes: list[str] = field(default_factory=list)


def new_request_id() -> str:
    return f"req_{uuid.uuid4().hex[:10]}"


def _fdict(f: Filter) -> dict:
    return {"dimension": f.dimension, "op": f.op.value, "values": list(f.values)}


def diff_requests(before: AnalyticalRequest | None, after: AnalyticalRequest) -> ContextDiff:
    d = ContextDiff(dimensions_before=list(before.dimensions) if before else [],
                    dimensions_after=list(after.dimensions))
    b = {f.dimension: f for f in before.filters} if before else {}
    a = {f.dimension: f for f in after.filters}
    for dim, f in a.items():
        if dim not in b:
            d.added.append(_fdict(f))
        elif b[dim] != f:
            d.modified.append({"before": _fdict(b[dim]), "after": _fdict(f)})
    for dim, f in b.items():
        if dim not in a:
            d.removed.append(_fdict(f))
    return d


def _apply(req: AnalyticalRequest, changes, allowed: tuple[str, ...]) -> tuple[AnalyticalRequest, str | None]:
    filters = {f.dimension: f for f in req.filters}
    dims = list(req.dimensions)
    start, end, gran = req.start, req.end_exclusive, req.time_granularity
    comparison, ranking, viz = req.comparison, req.ranking, None

    def check_dim(dim: str) -> None:
        if dim not in allowed:
            raise ProposalRejected(f"{dim} is not a valid dimension for {req.metric_id}")

    for c in changes:
        if isinstance(c, AddValue):
            check_dim(c.dimension)
            if c.dimension not in filters:
                raise ProposalRejected(f"add_value needs an existing {c.dimension} filter; use set")
            f = filters[c.dimension]
            filters[c.dimension] = Filter(dimension=f.dimension, op=f.op, values=f.values + c.values)
        elif isinstance(c, RemoveValue):
            check_dim(c.dimension)
            f = filters.get(c.dimension)
            if f is None:
                raise ProposalRejected(f"there is no {c.dimension} filter to remove values from")
            rest = tuple(v for v in f.values if v not in c.values)
            if rest:
                filters[c.dimension] = Filter(dimension=f.dimension, op=f.op, values=rest)
            else:
                filters.pop(c.dimension)
        elif isinstance(c, SetFilter):
            check_dim(c.dimension)
            filters[c.dimension] = Filter(dimension=c.dimension, op=c.op, values=c.values)
        elif isinstance(c, ClearFilter):
            if c.dimension not in filters:
                raise ProposalRejected(f"there is no {c.dimension} filter to remove")
            filters.pop(c.dimension)
        elif isinstance(c, SetGroupBy):
            for dim in c.dimensions:
                check_dim(dim)
            dims = list(dict.fromkeys(c.dimensions))
        elif isinstance(c, SetPeriod):
            start, end = c.start, c.end_exclusive
            gran = c.time_granularity or gran
            comparison = None
        elif isinstance(c, AddComparison):
            comparison = Comparison(start=c.start, end_exclusive=c.end_exclusive, label=c.label)
        elif isinstance(c, SetRanking):
            if not dims:
                raise ProposalRejected("ranking needs a grouping dimension (for example, by state)")
            ranking = Ranking(order=c.order, limit=c.limit)
        elif isinstance(c, VizOnly):
            viz = c.chart
    new = req.model_copy(update={
        "request_id": new_request_id(), "filters": tuple(filters[k] for k in sorted(filters)),
        "dimensions": tuple(dims), "start": start, "end_exclusive": end, "time_granularity": gran,
        "comparison": comparison, "ranking": ranking,
    })
    return AnalyticalRequest.model_validate(new.model_dump()), viz


def resolve(
    proposal: ContextChangeProposal,
    active: AnalyticalRequest | None,
    snapshot_for_domain: dict[str, str],
    data_date: date,
    pending: ContextChangeProposal | None = None,
) -> ResolveOutcome:
    out = ResolveOutcome()
    needs = set(proposal.question_needs)
    amb = [n.split(":", 1)[1] for n in needs if n.startswith("ambiguous_entity:")]
    if amb:
        out.clarification = Clarification(amb[0], [], "ambiguous_entity")
        return out

    # Answer to an earlier clarification: re-apply the pending proposal with the choice.
    if proposal.intent == ConversationIntent.CLARIFY_ANSWER:
        if pending is None:
            raise ProposalRejected("there is no open question to answer")
        changes = list(pending.changes)
        if "answer:split" in needs:
            for c in pending.changes:
                if isinstance(c, AddValue) and active and c.dimension not in active.dimensions:
                    changes.append(SetGroupBy(action="set_group_by", dimensions=(c.dimension, *active.dimensions)))
        replay = pending.model_copy(update={
            "changes": tuple(changes),
            "question_needs": tuple(n for n in pending.question_needs
                                    if n not in {"combine_or_split", "confirm_scope"}) + ("confirmed",),
        })
        return resolve(replay, active, snapshot_for_domain, data_date)

    if proposal.intent == ConversationIntent.VIZ_ONLY:
        if active is None:
            raise ProposalRejected("there is no previous result to re-chart")
        out.request = active
        out.viz = next((c.chart for c in proposal.changes if isinstance(c, VizOnly)), "table")
        return out

    if "no_metric" in needs or "no_change_understood" in needs:
        out.clarification = Clarification(
            "Which metric should I use? For example card revenue, delinquency rate or fraud loss.",
            ["card revenue", "delinquency rate", "fraud loss"], "metric")
        return out

    starting_fresh = proposal.intent in (ConversationIntent.NEW_QUESTION, ConversationIntent.TOPIC_SWITCH) \
        or (proposal.intent == ConversationIntent.DIAGNOSE and proposal.new_metric_id)
    if starting_fresh:
        metric_id = proposal.new_metric_id
        if metric_id is None:
            raise ProposalRejected("no certified metric identified")
        m = METRICS[metric_id]
        y, q = cal.quarter_of(data_date)
        s, e = cal.quarter_bounds(y, q)
        base = AnalyticalRequest(
            request_id=new_request_id(), domain=m.domain, metric_id=m.metric_id, metric_version=m.version,
            start=s, end_exclusive=e, time_granularity="quarter",
            snapshot_id=snapshot_for_domain[m.domain],  # resolved server-side per domain, never by the model
            calendar_version=cal.CALENDAR_VERSION,
        )
        inherited: list = []
        dropped: list[Filter] = []
        if proposal.intent == ConversationIntent.TOPIC_SWITCH and active is not None:
            explicit = {getattr(c, "dimension", None) for c in proposal.changes}
            explicit_period = any(isinstance(c, SetPeriod) for c in proposal.changes)
            for f in active.filters:
                if f.dimension in explicit:
                    continue
                if f.dimension in m.allowed_dimensions:
                    inherited.append(SetFilter(action="set", dimension=f.dimension, op=f.op, values=f.values))
                else:
                    dropped.append(f)
            if not explicit_period:
                inherited.append(SetPeriod(action="set_period", start=active.start, end_exclusive=active.end_exclusive,
                                           time_granularity=active.time_granularity))
            if dropped:
                out.notes.append("Removed filters that do not apply to " + m.metric_id + ": "
                                 + ", ".join(f"{f.dimension} {f.op.value} {list(f.values)}" for f in dropped))
            if any(f.dimension in SCOPE_DIMENSIONS for f in dropped) and "confirmed" not in needs:
                out.clarification = Clarification(
                    f"{m.metric_id} cannot keep your {', '.join(f.dimension for f in dropped)} filter, so the "
                    "scope would widen. Continue with the wider scope?", ["yes", "cancel"], "confirm_scope")
                return out
        req, _ = _apply(base, inherited + list(proposal.changes), m.allowed_dimensions)
        route = Route.DIAGNOSTIC if proposal.intent == ConversationIntent.DIAGNOSE else Route.CERTIFIED
        out.request = req.model_copy(update={"route": route})
        out.diff = diff_requests(active if proposal.intent == ConversationIntent.TOPIC_SWITCH else None, out.request)
        return out

    if active is None:
        raise ProposalRejected("there is no previous question to refine")

    if proposal.intent == ConversationIntent.DIAGNOSE:
        out.request = active.model_copy(update={"request_id": new_request_id(), "route": Route.DIAGNOSTIC})
        return out

    if proposal.base_request_id and proposal.base_request_id != active.request_id:
        raise ProposalRejected("the proposal refers to an outdated request; please ask again")

    if "combine_or_split" in needs and "confirmed" not in needs:
        dims = sorted({c.dimension for c in proposal.changes if isinstance(c, AddValue)})
        out.clarification = Clarification(
            f"Should I show {' and '.join(dims) or 'the values'} combined, or side by side?",
            ["side by side", "combined"], "combine_or_split")
        return out

    req, viz = _apply(active, proposal.changes, METRICS[active.metric_id].allowed_dimensions)
    out.request = req.model_copy(update={"route": Route.CERTIFIED, "case_id": None})
    out.viz = viz
    out.diff = diff_requests(active, out.request)
    return out
