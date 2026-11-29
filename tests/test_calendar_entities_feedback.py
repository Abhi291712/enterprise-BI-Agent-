from datetime import date

import pytest

from bi_agent import business_calendar as cal
from bi_agent.entities import resolve_entities
from bi_agent.feedback.loop import FeedbackLoop, ReviewError
from bi_agent.retrieval.schema_rag import SchemaRetriever

D = date(2026, 9, 30)


@pytest.mark.parametrize("text,start,end", [
    ("Q3 2026", date(2026, 7, 1), date(2026, 10, 1)),
    ("last quarter", date(2026, 4, 1), date(2026, 7, 1)),
    ("this quarter", date(2026, 7, 1), date(2026, 10, 1)),
    ("over the last six months", date(2026, 4, 1), date(2026, 10, 1)),
    ("year to date", date(2026, 1, 1), date(2026, 10, 1)),
    ("last month", date(2026, 8, 1), date(2026, 9, 1)),
])
def test_calendar(text, start, end):
    p = cal.resolve(text, D)
    assert (p.start, p.end_exclusive) == (start, end)


def test_previous_working_day_skips_holidays():
    assert cal.previous_working_day(date(2026, 9, 8)) == date(2026, 9, 4)  # Labor Day Monday


def test_entities():
    r = resolve_entities("Exclude premium customers in California and TX for commercial loans")
    assert r.values("state_code") == ["CA", "TX"]
    assert r.values("customer_segment") == ["premium"]
    assert r.values("product_line") == ["commercial"]
    assert resolve_entities("downtown branches").ambiguous


def test_retrieval_hides_restricted_metadata():
    rt = SchemaRetriever()
    ids = {d.doc_id for _, d in rt.search("fraud loss exposure", frozenset({"finance_analyst"}), k=20)}
    assert "metric:fraud_loss" not in ids
    ids = {d.doc_id for _, d in rt.search("fraud loss exposure", frozenset({"fraud_analyst"}), k=5)}
    assert "metric:fraud_loss" in ids


def test_feedback_controls():
    loop = FeedbackLoop(SchemaRetriever(), regression_gate=lambda: False)
    fb = loop.submit("turn_1", "a@x", -1, "wrong", {"snapshot_schema": "analytics_v2026q3_1"},
                     "q", "SELECT r.state_code FROM analytics_v2026q3_1.dim_region AS r")
    with pytest.raises(ReviewError):
        loop.review(fb.feedback_id, "a@x", True)  # self-review
    loop.review(fb.feedback_id, "b@x", True)
    with pytest.raises(ReviewError, match="regression"):
        loop.publish(fb.feedback_id)  # gate fails -> not published, index unchanged
    assert not any(d.kind == "example" for d in loop.retriever.docs)
