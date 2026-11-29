from datetime import date

import pytest
from pydantic import ValidationError

from bi_agent.contracts import (
    AddValue,
    AnalyticalRequest,
    ContextChangeProposal,
    ConversationIntent,
    Filter,
    FilterOp,
    ProposalRejected,
    SetFilter,
    SetGroupBy,
)
from bi_agent.conversation import resolver

SNAP = {"card_banking": "v2026q3_1", "lending": "v2026q3_1", "fraud": "v2026q3_1"}
DATA_DATE = date(2026, 9, 30)


def base(**kw):
    d = dict(request_id="req_001", domain="card_banking", metric_id="net_card_revenue", metric_version="v3",
             dimensions=("customer_segment",),
             filters=(Filter(dimension="state_code", op=FilterOp.IN, values=("CA",)),),
             start=date(2026, 4, 1), end_exclusive=date(2026, 10, 1), snapshot_id="v2026q3_1")
    d.update(kw)
    return AnalyticalRequest(**d)


def test_unknown_fields_rejected():
    with pytest.raises(ValidationError):
        AddValue(action="add_value", dimension="state_code", values=("TX",), op="in")  # add_value has no op
    with pytest.raises(ValidationError):
        ContextChangeProposal.model_validate({"intent": "refine", "snapshot_id": "v_evil"})


def test_one_filter_per_dimension():
    with pytest.raises(ValidationError):
        base(filters=(Filter(dimension="state_code", op=FilterOp.IN, values=("CA",)),
                      Filter(dimension="state_code", op=FilterOp.NOT_IN, values=("TX",))))


def test_flagship_include_texas_separately():
    """v1.2 corrected flagship example: CA+TX, exclude premium, grouped by state AND segment."""
    p = ContextChangeProposal(intent=ConversationIntent.REFINE, base_request_id="req_001", changes=(
        AddValue(action="add_value", dimension="state_code", values=("TX",)),
        SetFilter(action="set", dimension="customer_segment", op=FilterOp.NOT_IN, values=("premium",)),
        SetGroupBy(action="set_group_by", dimensions=("state_code", "customer_segment")),
    ))
    out = resolver.resolve(p, base(), SNAP, DATA_DATE)
    r = out.request
    assert r.filter_for("state_code").values == ("CA", "TX")
    assert r.filter_for("state_code").op == FilterOp.IN  # inherited, not proposed
    assert r.filter_for("customer_segment").op == FilterOp.NOT_IN
    assert r.dimensions == ("state_code", "customer_segment")
    assert r.snapshot_id == "v2026q3_1"
    assert out.diff.modified and out.diff.added


def test_add_value_inherits_not_in():
    req = base(filters=(Filter(dimension="customer_segment", op=FilterOp.NOT_IN, values=("premium",)),))
    p = ContextChangeProposal(intent=ConversationIntent.REFINE, changes=(
        AddValue(action="add_value", dimension="customer_segment", values=("affluent",)),))
    r = resolver.resolve(p, req, SNAP, DATA_DATE).request
    assert r.filter_for("customer_segment") == Filter(dimension="customer_segment", op=FilterOp.NOT_IN,
                                                      values=("premium", "affluent"))


def test_add_value_without_filter_rejected():
    p = ContextChangeProposal(intent=ConversationIntent.REFINE, changes=(
        AddValue(action="add_value", dimension="product", values=("Travel Card",)),))
    with pytest.raises(ProposalRejected, match="use set"):
        resolver.resolve(p, base(), SNAP, DATA_DATE)


def test_ambiguous_grouping_asks():
    p = ContextChangeProposal(intent=ConversationIntent.REFINE, question_needs=("combine_or_split",), changes=(
        AddValue(action="add_value", dimension="state_code", values=("TX",)),))
    out = resolver.resolve(p, base(), SNAP, DATA_DATE)
    assert out.request is None and out.clarification.kind == "combine_or_split"


def test_invalid_dimension_rejected():
    p = ContextChangeProposal(intent=ConversationIntent.REFINE, changes=(
        SetGroupBy(action="set_group_by", dimensions=("branch_manager_ssn",)),))
    with pytest.raises(ProposalRejected):
        resolver.resolve(p, base(), SNAP, DATA_DATE)


def test_stale_base_request_rejected():
    p = ContextChangeProposal(intent=ConversationIntent.REFINE, base_request_id="req_old", changes=(
        SetFilter(action="set", dimension="state_code", op=FilterOp.IN, values=("TX",)),))
    with pytest.raises(ProposalRejected, match="outdated"):
        resolver.resolve(p, base(), SNAP, DATA_DATE)


def test_topic_switch_dropping_scope_filter_confirms():
    lending = base(domain="lending", metric_id="delinquency_rate", metric_version="v4", dimensions=(),
                   filters=(Filter(dimension="product_line", op=FilterOp.IN, values=("commercial",)),))
    p = ContextChangeProposal(intent=ConversationIntent.TOPIC_SWITCH, new_metric_id="fraud_loss")
    out = resolver.resolve(p, lending, SNAP, DATA_DATE)
    assert out.clarification and out.clarification.kind == "confirm_scope"
    confirmed = p.model_copy(update={"question_needs": ("confirmed",)})
    out2 = resolver.resolve(confirmed, lending, SNAP, DATA_DATE)
    assert out2.request.metric_id == "fraud_loss" and not out2.request.filters
    assert out2.request.case_id is None
