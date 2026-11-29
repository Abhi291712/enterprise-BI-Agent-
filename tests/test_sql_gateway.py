from datetime import date

import pytest

from bi_agent.contracts import AnalyticalRequest, Filter, FilterOp, ProposalRejected
from bi_agent.semantic.compiler import compile_request
from bi_agent.sqlsafety.validator import validate

S = "analytics_v2026q3_1"


def req(**kw):
    d = dict(request_id="r", domain="card_banking", metric_id="net_card_revenue", metric_version="v3",
             start=date(2026, 7, 1), end_exclusive=date(2026, 10, 1), snapshot_id="v2026q3_1")
    d.update(kw)
    return AnalyticalRequest(**d)


def test_compiled_certified_sql_passes_gateway():
    for r in [req(), req(dimensions=("customer_segment", "state_code"),
                         filters=(Filter(dimension="state_code", op=FilterOp.IN, values=("CA", "TX")),)),
              req(metric_id="delinquency_rate", metric_version="v4", domain="lending", time_granularity="month")]:
        c = compile_request(r)
        assert validate(c.sql, S).ok, validate(c.sql, S).feedback()
        assert "'CA'" not in c.sql  # values are bound, never inlined


def test_metric_version_pinned():
    with pytest.raises(ProposalRejected):
        compile_request(req(metric_version="v1"))


@pytest.mark.parametrize("sql,code,forbidden", [
    ("SELECT set_config('app.user_id', 'cfo', false)", "function_not_allowed", True),
    ("SELECT 1; DROP TABLE analytics_v2026q3_1.dim_region", "multi_statement", True),
    ("DELETE FROM analytics_v2026q3_1.dim_region", "not_select", True),
    (f"SELECT r.state_code FROM {S}.dim_region r UNION SELECT r.state_code FROM {S}.dim_region r",
     "not_select", True),
    ("SELECT table_name FROM information_schema.tables", "schema_not_allowed", True),
    ("SELECT r.state_code FROM analytics_v2026q2_1.dim_region r", "schema_not_allowed", True),
    (f"SELECT f.net_revenue_usd FROM {S}.fact_daily_card_revenue f, {S}.dim_region r", "cartesian_join", False),
    (f"SELECT r.state_code FROM {S}.dim_region r WHERE r.state_code = 'CA'", "unbound_literal", False),
    (f"SELECT f.card_number FROM {S}.fact_daily_card_revenue f", "unknown_column", False),
    (f"SELECT * FROM {S}.dim_region", "star_select", False),
    (f"SELECT f.net_revenue_usd FROM {S}.fact_daily_card_revenue f JOIN {S}.dim_region r ON f.product_id = r.region_id",
     "join_not_approved", False),
    (f"SELECT r.state_code FROM {S}.secret_table r", "table_not_allowed", False),
])
def test_gateway_rejects(sql, code, forbidden):
    v = validate(sql, S)
    assert not v.ok
    assert code in {f.code for f in v.findings}, v.feedback()
    assert v.forbidden is forbidden


def test_syntax_error_is_repairable():
    v = validate("SELECT r.state_code FROM (", S)
    assert not v.ok and not v.forbidden
