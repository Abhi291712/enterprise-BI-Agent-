"""v1.2.2: disclosure control on exploratory SQL, period differencing, budgets, shared store."""

from datetime import date

import pytest

from bi_agent.contracts import AnalyticalRequest, Filter, FilterOp
from bi_agent.executor_service.core import Forbidden
from bi_agent.privacy.disclosure import differencing_check
from tests.test_executor_security import exec_token, req

S = "v2026q3_1"
A = f"analytics_{S}"
FROM = (f"FROM {A}.fact_daily_card_revenue AS f JOIN {A}.dim_region AS r ON f.region_id = r.region_id "
        f"JOIN {A}.dim_product AS p ON f.product_id = p.product_id "
        f"JOIN {A}.dim_segment AS g ON f.segment_id = g.segment_id ")
DATES = "WHERE f.business_date >= $start_date AND f.business_date < $end_date"
Q3 = {"start_date": date(2026, 7, 1), "end_date": date(2026, 10, 1)}


def run_sql(stack, user, sql, params, run="run-x"):
    return stack.core.execute_sql(exec_token(stack, user, run), sql, {**Q3, **params}, S, "x", run)


def test_model_written_population_column_is_rejected(stack):
    sql = (f"SELECT r.state_code AS state_code, SUM(f.net_revenue_usd) AS value, 999 AS _population {FROM}{DATES} "
           "GROUP BY 1")
    with pytest.raises(Forbidden, match="reserved"):
        run_sql(stack, "cfo", sql, {})


def test_exploratory_small_group_suppressed_by_executor_population(stack):
    sql = (f"SELECT g.segment_name AS segment, SUM(f.net_revenue_usd) AS revenue, COUNT(f.customer_count) AS n "
           f"{FROM}{DATES} "
           "AND r.state_code IN ($s) AND p.product_name IN ($p) GROUP BY 1 ORDER BY 1")
    res = run_sql(stack, "cfo", sql, {"s": "NV", "p": "Travel Card"})
    premium = next(r for r in res.rows if r["segment"] == "premium")
    assert premium["revenue"] is None and premium["n"] is None and premium["suppressed"]  # all value columns
    assert "_population" not in res.columns and all("_population" not in r for r in res.rows)
    # complementary suppression: the hidden cell cannot be recovered from the visible ones
    assert sum(1 for r in res.rows if r.get("suppressed")) >= 2


@pytest.mark.parametrize("sql,why", [
    (f"SELECT f.net_revenue_usd AS v {FROM}{DATES}", "GROUP BY"),                                   # row-level
    (f"SELECT r.state_code AS s, SUM(f.net_revenue_usd) AS v {FROM}{DATES} GROUP BY 1 "
     "HAVING SUM(f.customer_count) < 5", "HAVING"),
    (f"SELECT r.state_code AS s, MAX(f.net_revenue_usd) AS v {FROM}{DATES} GROUP BY 1", "MIN/MAX"),
    (f"SELECT f.business_date AS d, SUM(f.net_revenue_usd) AS v {FROM}{DATES} GROUP BY 1", "dimension"),
    (f"SELECT r.state_code AS s, SUM(f.net_revenue_usd) AS v {FROM}{DATES} AND (r.state_code IN ($s) "
     "OR g.segment_name IN ($s)) GROUP BY 1", "filter shape"),
    (f"SELECT r.state_code AS s, SUM(f.net_revenue_usd) AS v {FROM}WHERE f.business_date >= $start_date "
     "GROUP BY 1", "date range"),
    (f"SELECT r.state_code AS s, SUM(f.net_revenue_usd) AS v {FROM}{DATES} AND f.net_revenue_usd IN ($s) "
     "GROUP BY 1", "certified dimension"),
])
def test_unsafe_exploratory_shapes_refused(stack, sql, why):
    with pytest.raises(Forbidden, match="refused"):
        run_sql(stack, "cfo", sql, {"s": "CA"})


def test_exploratory_cannot_read_case_table(stack):
    sql = (f"SELECT r.state_code AS s, SUM(c.confirmed_loss_usd) AS v FROM {A}.fact_fraud_case_alerts AS c "
           f"JOIN {A}.dim_region AS r ON c.region_id = r.region_id WHERE c.alert_date >= $start_date "
           "AND c.alert_date < $end_date GROUP BY 1")
    with pytest.raises(Forbidden, match="case"):
        run_sql(stack, "fraud", sql, {})


def test_exploratory_respects_metric_roles(stack):
    sql = (f"SELECT r.state_code AS s, SUM(a.confirmed_loss_usd) AS v FROM {A}.fact_fraud_alerts AS a "
           f"JOIN {A}.dim_region AS r ON a.region_id = r.region_id WHERE a.alert_date >= $start_date "
           "AND a.alert_date < $end_date GROUP BY 1")
    with pytest.raises(Forbidden):
        run_sql(stack, "analyst", sql, {})


def test_cross_route_differencing_blocked(stack):
    """Certified 'NV Travel Card, mass+premium' then exploratory 'mass only' reveals the 4-customer group."""
    core = stack.core
    cert = req(filters=(Filter(dimension="state_code", op=FilterOp.IN, values=("NV",)),
                        Filter(dimension="product", op=FilterOp.IN, values=("Travel Card",)),
                        Filter(dimension="customer_segment", op=FilterOp.IN, values=("mass", "premium"))))
    core.execute_certified(exec_token(stack, "cfo", "c1"), cert, "q", "c1")
    sql = (f"SELECT r.state_code AS state_code, SUM(f.net_revenue_usd) AS value {FROM}{DATES} "
           "AND r.state_code IN ($s) AND p.product_name IN ($p) AND g.segment_name IN ($g) GROUP BY 1")
    with pytest.raises(Forbidden, match="too few|group under|differ"):
        run_sql(stack, "cfo", sql, {"s": "NV", "p": "Travel Card", "g": "mass"}, run="c2")


def test_period_differencing_detected():
    """Q3 then Jul-Aug for the same slice reveals September; refused if September's group is small."""
    q3 = AnalyticalRequest(request_id="a", domain="card_banking", metric_id="net_card_revenue",
                           metric_version="v3", start=date(2026, 7, 1), end_exclusive=date(2026, 10, 1),
                           snapshot_id=S)
    julaug = q3.model_copy(update={"request_id": "b", "end_exclusive": date(2026, 9, 1)})
    seen = []

    def pop_in_period(r):
        seen.append((r.start, r.end_exclusive))
        return 3  # September has 3 customers
    problem = differencing_check(julaug, [q3], lambda *a: 10_000, pop_in_period)
    assert problem and "period" in problem
    assert seen == [(date(2026, 9, 1), date(2026, 10, 1))]
    assert differencing_check(julaug, [q3], lambda *a: 10_000, lambda r: 500) is None


def test_failed_execution_releases_reservation(stack, monkeypatch):
    core = stack.core
    r = req(request_id="f1", filters=(Filter(dimension="state_code", op=FilterOp.IN, values=("CA",)),))
    p_ref = core.directory.resolve("cfo@bank.example").principal_ref

    def boom(*a, **k):
        raise RuntimeError("warehouse down")
    monkeypatch.setattr(core.db, "run", boom)
    with pytest.raises(RuntimeError):
        core.execute_certified(exec_token(stack, "cfo", "f"), r, "q", "f")
    with core.store._txn() as cur:
        cur.execute("SELECT COUNT(*) FROM privacy_history WHERE principal = ?", (p_ref,))
        assert cur.fetchone()[0] == 0
