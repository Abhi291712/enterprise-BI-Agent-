"""v1.2.3 regression tests: strict exploratory measures, disclosure-safe ranking, pairwise
differencing, physical budget + deadline, cross-replica cancel, shared entitlements and audit."""

import threading
import time
from datetime import date, timedelta

import pytest
from test_executor_security import exec_token, req

import bi_agent.executor_service.core as core_mod
from bi_agent.contracts import Filter, FilterOp, Ranking
from bi_agent.executor import QueryCancelled
from bi_agent.executor_service.core import ExecutorCore, Forbidden, TooMany
from bi_agent.executor_service.directory import NotEntitled
from bi_agent.security.authz import DEMO_PRINCIPALS
from bi_agent.warehouse.seed import seed

S = "v2026q3_1"
A = f"analytics_{S}"
FROM = (f"FROM {A}.fact_daily_card_revenue AS f JOIN {A}.dim_region AS r ON f.region_id = r.region_id "
        f"JOIN {A}.dim_product AS p ON f.product_id = p.product_id "
        f"JOIN {A}.dim_segment AS g ON f.segment_id = g.segment_id ")
DATES = "WHERE f.business_date >= $start_date AND f.business_date < $end_date"
Q3 = {"start_date": date(2026, 7, 1), "end_date": date(2026, 10, 1)}
NV_TRAVEL = (Filter(dimension="state_code", op=FilterOp.IN, values=("NV",)),
             Filter(dimension="product", op=FilterOp.IN, values=("Travel Card",)))


def run_sql(stack, sql, params=None, user="cfo", run="r"):
    return stack.core.execute_sql(exec_token(stack, user, run), sql, {**Q3, **(params or {})}, S, "x", run)


def certified(stack, r, run, user="cfo"):
    return stack.core.execute_certified(exec_token(stack, user, run), r, "q", run)


# ---------------------------------------------------------------- 1. exploratory measure grammar
@pytest.mark.parametrize("measure,why", [
    ("SUM(CASE WHEN g.segment_name = $s THEN f.net_revenue_usd END)", "conditional"),
    ("SUM(f.net_revenue_usd) FILTER (WHERE g.segment_name = $s)", "Filter"),
    ("COUNT(DISTINCT f.customer_count)", "DISTINCT"),
    ("SUM(f.region_id)", "approved measure"),
    ("SUM(f.net_revenue_usd * CASE WHEN g.segment_name = $s THEN 1 ELSE 0 END)", "approved measure"),
    ("SUM(f.net_revenue_usd) + LENGTH(g.segment_name)", "not an approved function"),  # validator layer
])
def test_conditional_and_non_measure_aggregates_refused(stack, measure, why):
    sql = f"SELECT r.state_code AS state_code, {measure} AS v {FROM}{DATES} GROUP BY 1"
    with pytest.raises(Forbidden, match=why):
        run_sql(stack, sql, {"s": "premium"})


def test_allowed_measure_grammar_still_works(stack):
    sql = (f"SELECT r.state_code AS state_code, CAST(SUM(f.net_revenue_usd) AS DOUBLE) / "
           f"NULLIF(SUM(f.customer_count), 0) AS per_customer {FROM}{DATES} GROUP BY 1 ORDER BY 1")
    assert run_sql(stack, sql).rows


def test_duplicate_output_names_refused(stack):
    sql = (f"SELECT r.state_code AS v, SUM(f.net_revenue_usd) AS v {FROM}{DATES} GROUP BY 1")
    with pytest.raises(Forbidden, match="unique"):
        run_sql(stack, sql)


def test_ordering_by_measure_refused(stack):
    sql = (f"SELECT g.segment_name AS seg, SUM(f.net_revenue_usd) AS v {FROM}{DATES} "
           "AND r.state_code IN ($a) GROUP BY 1 ORDER BY v DESC LIMIT 1")
    with pytest.raises(Forbidden, match="ORDER BY"):
        run_sql(stack, sql, {"a": "NV"})
    ok = sql.replace("ORDER BY v DESC LIMIT 1", "ORDER BY seg")
    assert run_sql(stack, ok, {"a": "NV"}, run="r2").rows


# ---------------------------------------------------------------- 2. certified ranking
def test_certified_ranking_never_ranks_small_groups(stack):
    r = req(dimensions=("customer_segment",), filters=NV_TRAVEL, ranking=Ranking(order="asc", limit=5))
    res = certified(stack, r, "rank")
    segs = {row["customer_segment"] for row in res.rows}
    assert "premium" not in segs and segs  # the 4-customer group is not placed in the order at all
    assert not any(row.get("suppressed") for row in res.rows)


# ---------------------------------------------------------------- 3. pairwise differencing
def test_differencing_unfiltered_vs_not_in(stack):
    """Old heuristic skipped this (one side had no segment filter); the region probe catches it."""
    certified(stack, req(request_id="a", filters=NV_TRAVEL), "d1")
    excl = req(request_id="b", filters=NV_TRAVEL + (
        Filter(dimension="customer_segment", op=FilterOp.NOT_IN, values=("premium",)),))
    with pytest.raises(Forbidden, match="minimum size"):
        certified(stack, excl, "d2")


def test_differencing_across_metrics_on_the_same_fact(stack):
    both = req(request_id="a", metric_id="card_interest_revenue", metric_version="v2", filters=NV_TRAVEL + (
        Filter(dimension="customer_segment", op=FilterOp.IN, values=("mass", "premium")),))
    certified(stack, both, "m1")
    mass = req(request_id="b", filters=NV_TRAVEL + (
        Filter(dimension="customer_segment", op=FilterOp.IN, values=("mass",)),))
    with pytest.raises(Forbidden, match="minimum size"):
        certified(stack, mass, "m2")


def test_period_differencing_on_real_rows(stack):
    """A product that is large in Jul-Aug but has 3 customers in September: Q3 minus Jul-Aug is refused."""
    con = stack.core.db.con
    con.execute(f"INSERT INTO {A}.dim_product VALUES (99, 'Pilot Card', 'cards')")
    ca = con.execute(f"SELECT region_id FROM {A}.dim_region WHERE state_code = 'CA'").fetchone()[0]
    d = date(2026, 7, 1)
    while d < date(2026, 10, 1):
        n = 50 if d.month < 9 else 3
        con.execute(f"INSERT INTO {A}.fact_daily_card_revenue VALUES (?, ?, 99, 1, 10, 5, 1, 16, ?)", [d, ca, n])
        d += timedelta(days=1)
    pilot = (Filter(dimension="state_code", op=FilterOp.IN, values=("CA",)),
             Filter(dimension="product", op=FilterOp.IN, values=("Pilot Card",)))
    certified(stack, req(request_id="q3", filters=pilot), "p1")
    julaug = req(request_id="ja", filters=pilot, end_exclusive="2026-09-01")
    with pytest.raises(Forbidden, match="minimum size"):
        certified(stack, julaug, "p2")


def test_identical_and_safe_followups_still_allowed(stack):
    certified(stack, req(request_id="a", filters=NV_TRAVEL), "s1")
    certified(stack, req(request_id="b", filters=NV_TRAVEL, dimensions=("customer_segment",)), "s2")  # regroup
    wider = (Filter(dimension="state_code", op=FilterOp.IN, values=("NV", "CA")), NV_TRAVEL[1])
    certified(stack, req(request_id="c", filters=wider), "s3")  # adds a large group


# ---------------------------------------------------------------- 4. physical budget + deadline
def test_probes_count_against_physical_statement_budget(stack, monkeypatch):
    monkeypatch.setattr(core_mod, "RUN_STATEMENT_BUDGET", 3)
    ca = (Filter(dimension="state_code", op=FilterOp.IN, values=("CA",)),)
    certified(stack, req(request_id="a", filters=ca), "pb")  # 1 statement, no history
    canv = (Filter(dimension="state_code", op=FilterOp.IN, values=("CA", "NV")),)
    certified(stack, req(request_id="b", filters=canv), "pb")  # 1 probe + 1 statement = 3
    az = (Filter(dimension="state_code", op=FilterOp.IN, values=("AZ",)),)
    with pytest.raises(TooMany, match="warehouse statement budget"):
        certified(stack, req(request_id="c", filters=az), "pb")


def test_shared_run_deadline(stack, monkeypatch):
    monkeypatch.setattr(core_mod, "RUN_DEADLINE_S", 0.3)
    certified(stack, req(request_id="a"), "dl")
    time.sleep(0.4)
    ca = (Filter(dimension="state_code", op=FilterOp.IN, values=("CA",)),)
    with pytest.raises(TooMany, match="deadline"):
        certified(stack, req(request_id="b", filters=ca), "dl")


# ---------------------------------------------------------------- 5. second replica on the same store
@pytest.fixture
def replica_b(stack):
    return ExecutorCore(seed(":memory:"), stack.core.verifier, store=stack.core.store, instance_id="exec-B")


def test_cancel_on_replica_a_stops_statement_on_replica_b(stack, replica_b):
    p, run = DEMO_PRINCIPALS["cfo"], "cx-1"
    out = {}

    def long_query():
        t0 = time.time()
        try:
            replica_b.db.run(p, "SELECT COUNT(*) AS n FROM range(100000000000)", {}, S, logical_id="slow",
                             run_id=run, idempotent=False, trusted=True,
                             should_cancel=lambda: replica_b.store.is_cancelled(run))
            out["r"] = "finished"
        except QueryCancelled:
            out["r"] = "cancelled"
        out["t"] = time.time() - t0

    th = threading.Thread(target=long_query)
    th.start()
    time.sleep(0.5)
    assert stack.core.cancel(exec_token(stack, "cfo", run), run)  # request lands on replica A
    th.join(20)
    assert out["r"] == "cancelled" and out["t"] < 10


def test_cancelled_run_refuses_new_statements(stack):
    stack.core.cancel(exec_token(stack, "cfo", "cx-2"), "cx-2")
    with pytest.raises(QueryCancelled):
        certified(stack, req(request_id="z"), "cx-2")


def test_revocation_on_one_replica_applies_on_the_other(stack, replica_b):
    sub = DEMO_PRINCIPALS["analyst"].user_id
    assert replica_b.directory.resolve(sub)
    stack.core.directory.revoke(sub)
    with pytest.raises(NotEntitled):
        replica_b.directory.resolve(sub)
    upd = stack.core.directory.update(DEMO_PRINCIPALS["west_rm"].user_id, allowed_states={"CA"})
    assert replica_b.directory.resolve(upd.user_id).permission_version == upd.permission_version


def test_audit_chain_shared_across_replicas(stack, replica_b):
    certified(stack, req(request_id="a"), "au")
    kinds = [e["kind"] for e in replica_b.audit.events]
    assert "query.executed" in kinds and replica_b.audit.verify()
