import pytest

from bi_agent.conversation.store import TurnStatus, VersionConflict


def test_worked_example_and_eight_turn_flagship(chat):
    c = chat()
    r1 = c.ask("Show credit card revenue in California for Q3 2026")
    assert r1["status"] == "succeeded" and "$17.6M" in r1["text"] and r1["certified"]
    r2 = c.ask("Compare it with the previous quarter")
    assert "$20.0M" in r2["text"] and "−12.0%" in r2["text"]
    r3 = c.ask("Why did it decline?")
    assert r3["route"] == "diagnostic"
    for s in ("−$1.2M", "50.0%", "33.3%", "16.7%", "not established causes"):
        assert s in r3["text"]
    r4 = c.ask("Break it down by customer segment")
    assert c.active.dimensions == ("customer_segment",)
    r5 = c.ask("Exclude premium customers")
    assert c.active.filter_for("customer_segment").values == ("premium",)
    r6 = c.ask("Now do the same for Texas")
    assert c.active.filter_for("state_code").values == ("TX",)
    assert c.active.filter_for("customer_segment") is not None  # context retained
    r7 = c.ask("Show me the first comparison again")
    assert c.active.comparison is not None and "$20.0M" in r7["text"]
    r8 = c.ask("Generate a PDF comparing both states")
    assert r8["route"] == "report" and r8["report_result_ids"]
    assert all(r["status"] == "succeeded" for r in (r4, r5, r6))


def test_include_value_asks_combined_or_side_by_side(chat):
    c = chat()
    c.ask("Card revenue in California for Q3 2026 by segment")
    q = c.ask("Include Texas")
    assert q["status"] == "clarification" and q["kind"] == "combine_or_split"
    a = c.ask("side by side")
    assert a["status"] == "succeeded"
    assert c.active.dimensions == ("state_code", "customer_segment")
    assert c.active.filter_for("state_code").values == ("CA", "TX")


def test_combined_answer_keeps_grouping(chat):
    c = chat()
    c.ask("Card revenue in California for Q3 2026")
    c.ask("Include Texas")
    a = c.ask("combined")
    assert a["status"] == "succeeded" and c.active.dimensions == ()
    assert "$32.2M" in a["text"]  # CA 17.6 + TX 14.6 (synthetic)


def test_new_turn_cancels_pending_clarification(chat):
    c = chat()
    c.ask("Card revenue in California for Q3 2026")
    c.ask("Include Texas")
    pending_turn = c.c.turns[-1]
    r = c.ask("What was delinquency in California over the last six months?")
    assert r["status"] == "succeeded"
    assert pending_turn.status == TurnStatus.CANCELLED
    assert c.c.pending_proposal is None


def test_failed_turn_does_not_become_context(chat):
    c = chat("ca_rm")
    c.ask("Card revenue in California for Q3 2026")
    before = c.active
    r = c.ask("Now do the same for Texas")
    assert r["status"] == "rejected"
    assert c.active == before


def test_viz_only_reuses_result_without_sql(chat, core):
    c = chat()
    c.ask("Card revenue in California for Q3 2026 by segment")
    executed = len([e for e in core.audit.events if e["kind"] == "query.executed"])
    r = c.ask("Make it a pie chart")
    assert r["chart"]["type"] == "pie"
    assert len([e for e in core.audit.events if e["kind"] == "query.executed"]) == executed


def test_invalid_pie_falls_back(chat):
    c = chat()
    c.ask("Card revenue in California and Texas for Q3 2026 by segment, side by side")
    c.ask("Compare it with the previous quarter")
    r = c.ask("Make it a pie chart")
    assert r["chart"]["type"] == "bar" and any("pie chart" in n for n in r["notes"])


def test_undo_restores_previous_request_revalidated(chat):
    c = chat()
    c.ask("Card revenue in California for Q3 2026")
    first = c.active
    c.ask("Exclude premium customers")
    u = c.undo()
    assert u["status"] == "succeeded"
    assert c.active.filters == first.filters and c.active.request_id != first.request_id
    assert c.c.turns[-1].kind == "undo"
    u2 = c.undo()
    assert u2["status"] == "failed"  # nothing further back: undo is not a redo


def test_topic_switch_needs_confirmation_when_scope_widens(chat):
    c = chat()
    c.ask("What was the delinquency rate for commercial loans in Q3 2026?")
    q = c.ask("What is our fraud exposure in Q3 2026?")
    assert q["status"] == "clarification" and q["kind"] == "confirm_scope"
    a = c.ask("yes")
    assert a["status"] == "succeeded" and c.active.metric_id == "fraud_loss"


def test_version_conflict_and_idempotency(agent, P):
    p = P["cfo"]  # store-level test: ownership key only
    conv = agent.store.create(p.principal_ref)
    t1, _, replay = agent.store.accept_turn(conv.conversation_id, p.principal_ref, 0, "Card revenue Q3 2026", "k1")
    assert not replay
    with pytest.raises(VersionConflict):  # second tab, same version, while the first is running
        agent.store.accept_turn(conv.conversation_id, p.principal_ref, 0, "Card revenue Q2 2026", "k2")
    again, _, replay = agent.store.accept_turn(conv.conversation_id, p.principal_ref, 0, "Card revenue Q3 2026", "k1")
    assert replay and again.turn_id == t1.turn_id


def test_historical_reference_uses_current_permissions(chat):
    c = chat("west_rm")
    c.ask("Card revenue by state for Q3 2026")
    c.ask("Compare it with the previous quarter")
    r = c.ask("Show me the first comparison again")
    assert {row["state_code"] for row in r["rows"]} <= {"CA", "NV", "AZ"}


def test_delinquency_trend_and_diagnosis(chat):
    c = chat("risk")
    r = c.ask("What was delinquency in California over the last six months?")
    assert "Sep 2026" in r["text"]
    d = c.ask("why did it increase?")
    assert d["status"] == "succeeded" and "Auto Loan" in d["text"]


def test_exploratory_path_repairs_and_labels(chat, agent):
    r = chat().ask("Show revenue per customer in California and Texas for Q3 2026")
    assert r["status"] == "succeeded" and r["route"] == "exploratory" and not r["certified"]
    assert any("Exploratory" in n for n in r["notes"])


def test_ambiguous_entity_clarifies(chat):
    r = chat().ask("Show card revenue in Northern California")
    assert r["status"] == "clarification"


def test_query_budget_and_cost_evidence(chat):
    c = chat()
    c.ask("Card revenue in California for Q3 2026")
    r = c.ask("Why did it decline?")
    assert r["evidence"]["llm_calls"] >= 1 and float(r["evidence"]["est_inference_usd"]) > 0
    assert len(r["evidence"]["query_ids"]) <= 8


def test_chart_after_diagnostic_requeries_the_series(chat):
    c = chat("cfo")
    c.ask("What was card revenue in California for Q3 2026?")
    c.ask("Why did it drop?")
    r = c.ask("Show it as a bar chart")
    assert r["status"] == "succeeded", r
    rows = r.get("rows") or r.get("answer", {}).get("rows")
    assert rows and "period_start" in rows[0]
