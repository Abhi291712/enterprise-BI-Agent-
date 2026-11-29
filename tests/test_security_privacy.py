from datetime import date

import pytest

from bi_agent.audit import AuditLedger
from bi_agent.cache import cache_key
from bi_agent.contracts import AnalyticalRequest, Filter, FilterOp, ProposalRejected
from bi_agent.privacy.disclosure import apply_min_group
from bi_agent.security.authz import Unauthorized, authorize
from bi_agent.semantic.compiler import compile_request

S = "v2026q3_1"


def req(**kw):
    d = dict(request_id="r", domain="card_banking", metric_id="net_card_revenue", metric_version="v3",
             start=date(2026, 7, 1), end_exclusive=date(2026, 10, 1), snapshot_id=S)
    d.update(kw)
    return AnalyticalRequest(**d)


def test_rls_limits_rows_even_when_sql_omits_the_filter(core, P):
    c = compile_request(req(dimensions=("state_code",)))
    rows = core.db.run(P["west_rm"], c.sql, c.params, S, "t1").rows
    assert {r["state_code"] for r in rows} == {"CA", "NV", "AZ"}
    total_cfo = core.db.run(P["cfo"], c.sql, c.params, S, "t2").rows
    assert len(total_cfo) == 6


def test_explicit_out_of_scope_request_refused(P):
    with pytest.raises(Unauthorized):
        authorize(P["ca_rm"], req(filters=(Filter(dimension="state_code", op=FilterOp.IN, values=("TX",)),)))


def test_restricted_metric_needs_role(P):
    fraud = req(domain="fraud", metric_id="fraud_loss", metric_version="v1")
    with pytest.raises(Unauthorized):
        authorize(P["analyst"], fraud)
    assert authorize(P["fraud"], fraud).allowed


def test_case_scope_required_for_case_access(P):
    case = req(domain="fraud", metric_id="case_fraud_loss", metric_version="v1", case_id="CASE-9999")
    with pytest.raises(Unauthorized):
        authorize(P["fraud"], case)  # not assigned
    with pytest.raises(Unauthorized):
        authorize(P["fraud"], case.model_copy(update={"case_id": None}))  # case metric needs a case
    assert authorize(P["fraud"], case.model_copy(update={"case_id": "CASE-1042"})).allowed
    # v1.2.2: a case_id never exempts an aggregate (non-case) metric from disclosure rules
    agg = req(domain="fraud", metric_id="fraud_loss", metric_version="v1", case_id="CASE-1042")
    with pytest.raises(Unauthorized):
        authorize(P["fraud"], agg)


def test_executor_revalidates_sql(core, P):
    with pytest.raises(ProposalRejected):
        core.db.run(P["cfo"], "SELECT set_config('x','y',false)", {}, S, "t")


def test_idempotent_execution(core, P):
    c = compile_request(req())
    a = core.db.run(P["cfo"], c.sql, c.params, S, "same-logical-id")
    b = core.db.run(P["cfo"], c.sql, c.params, S, "same-logical-id")
    assert b.replayed and a.query_id == b.query_id


def test_min_group_and_complementary_suppression():
    rows = [{"period_start": 1, "customer_segment": s, "value": v, "_population": n}
            for s, v, n in [("a", 100, 500), ("b", 50, 40), ("c", 7, 3)]]
    out = apply_min_group(rows, "_population")
    hidden = [r["customer_segment"] for r in out.rows if r.get("suppressed")]
    assert hidden == ["b", "c"]  # c is small; b hidden too so c can't be derived from a total
    assert all("_population" not in r for r in out.rows)


def test_tiny_group_suppressed_end_to_end(chat):
    r = chat().ask("Card revenue in Nevada for Q3 2026 by segment for travel card")
    premium = next(x for x in r["rows"] if x["customer_segment"] == "premium")
    assert premium["value"] is None and premium["suppressed"]
    assert "suppressed" in r["text"]


def test_differencing_attack_refused(chat):
    c = chat()
    c.ask("Card revenue in Nevada for Q3 2026 for travel card")
    r = c.ask("Exclude premium customers")
    assert r["status"] == "rejected" and "group under" in r["message"]


def test_audit_ledger_detects_tampering():
    led = AuditLedger()
    led.record("a", "u", x=1)
    led.record("b", "u", x=2)
    assert led.verify()
    led.events[0]["data"]["x"] = 99
    assert not led.verify()


def test_cache_key_is_scoped(P):
    r = req()
    k1 = cache_key(P["cfo"], r, "h")
    assert k1 != cache_key(P["west_rm"], r, "h")
    assert k1 != cache_key(P["cfo"].__class__(**{**P["cfo"].__dict__, "permission_version": 2}), r, "h")
    assert k1 != cache_key(P["cfo"], r.model_copy(update={"snapshot_id": "v2026q2_1"}), "h")
