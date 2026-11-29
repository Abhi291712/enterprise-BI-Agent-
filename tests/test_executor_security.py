"""Adversarial acceptance tests for the executor trust boundary (v1.2.1 security checklist)."""

import ast
import threading
import uuid
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from bi_agent.contracts import AnalyticalRequest, Filter, FilterOp
from bi_agent.executor_service.app import create_executor_app
from bi_agent.executor_service.core import Forbidden, Unauthenticated
from bi_agent.identity.idp import IdentityProvider
from bi_agent.identity.tokens import API_AUDIENCE, EXECUTOR_AUDIENCE

SECRET = "svc-test-secret"
S = "v2026q3_1"
CFO, CA_RM, ANALYST, FRAUD = ("cfo@bank.example", "ca.manager@bank.example", "analyst@bank.example",
                              "fraud@bank.example")


def req(**kw) -> AnalyticalRequest:
    d = {"request_id": "r", "domain": "card_banking", "metric_id": "net_card_revenue", "metric_version": "v3",
         "start": date(2026, 7, 1), "end_exclusive": date(2026, 10, 1), "snapshot_id": S}
    d.update(kw)
    return AnalyticalRequest(**d)


def body(r: AnalyticalRequest, run_id: str, logical="q1") -> dict:
    return {"request": r.model_dump(mode="json"), "logical_id": logical, "run_id": run_id}


@pytest.fixture()
def http(stack):
    return TestClient(create_executor_app(stack.core, SECRET))


def exec_token(stack, username: str, run_id: str) -> str:
    return stack.broker.exchange(stack.idp.login(username), run_id)


def call(http, token, payload, secret=SECRET, path="/v1/execute/certified"):
    h = {"Authorization": f"Bearer {token}"}
    if secret:
        h["X-Service-Auth"] = secret
    return http.post(path, json=payload, headers=h)


# 1 ---------------------------------------------------------------------------------------
def test_forged_principal_rejected(stack, http):
    tok = exec_token(stack, "ca_rm", "run1")
    forged = {**body(req(), "run1"), "principal": {"user_id": CFO, "roles": ["cfo"]}}
    assert call(http, tok, forged).status_code == 422  # unknown field, cannot smuggle identity
    tx = req(filters=(Filter(dimension="state_code", op=FilterOp.IN, values=("TX",)),))
    r = call(http, tok, body(tx, "run1"))
    assert r.status_code == 403 and "TX" in r.json()["detail"]


# 2 ---------------------------------------------------------------------------------------
def test_expired_token_rejected(stack, http):
    tok = stack.idp._mint(CFO, EXECUTOR_AUDIENCE, ttl_s=-60, rid="run1")
    r = call(http, tok, body(req(), "run1"))
    assert r.status_code == 401 and "expired" in r.json()["detail"]


# 3 ---------------------------------------------------------------------------------------
def test_wrong_audience_rejected(stack, http):
    session_token = stack.idp.login("cfo")  # audience bi-agent-api
    r = call(http, session_token, body(req(), "run1"))
    assert r.status_code == 401 and "audience" in r.json()["detail"]


# 4 ---------------------------------------------------------------------------------------
def test_invalid_signature_rejected(stack, http):
    rogue = IdentityProvider()  # attacker-controlled key
    forged = rogue._mint(CFO, EXECUTOR_AUDIENCE, ttl_s=60, rid="run1")
    assert call(http, forged, body(req(), "run1")).status_code == 401
    good = exec_token(stack, "ca_rm", "run1")
    head, payload, sig = good.split(".")
    tampered = ".".join([head, payload[:-4] + ("AAAA" if payload[-4:] != "AAAA" else "BBBB"), sig])
    assert call(http, tampered, body(req(), "run1")).status_code == 401


def test_agent_cannot_mint_tokens(stack):
    """The API side holds the public key and client credentials only."""
    assert not hasattr(stack.broker, "_key")
    src = (Path(__file__).resolve().parents[1] / "src/bi_agent/api/app.py").read_text()
    assert "Ed25519PrivateKey" not in src and "sign(" not in src


# 5 ---------------------------------------------------------------------------------------
def test_direct_executor_request_without_service_auth_rejected(stack, http):
    tok = exec_token(stack, "cfo", "run1")
    assert call(http, tok, body(req(), "run1"), secret=None).status_code == 401
    assert call(http, tok, body(req(), "run1"), secret="guess").status_code == 401
    assert http.get("/v1/whoami", headers={"Authorization": f"Bearer {tok}"}).status_code == 401


# 6 (IAM) is covered in test_infra_policy.py ------------------------------------------------

# 7 ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("sql", [
    f"SELECT r.ssn FROM analytics_{S}.dim_region AS r",
    f"SELECT x.state_code FROM analytics_{S}.customer_pii AS x",
    "SELECT table_name FROM information_schema.tables",
])
def test_unauthorized_tables_and_columns_rejected(stack, http, sql):
    tok = exec_token(stack, "cfo", "run1")
    r = call(http, tok, {"sql": sql, "params": {}, "snapshot_id": S, "logical_id": "x", "run_id": "run1"},
             path="/v1/execute/sql")
    assert r.status_code in (400, 403)


def test_restricted_table_needs_role(stack, http):
    tok = exec_token(stack, "analyst", "run1")
    sql = (f"SELECT SUM(f.confirmed_loss_usd) AS value FROM analytics_{S}.fact_fraud_alerts AS f "
           "WHERE f.alert_date >= $start_date AND f.alert_date < $end_date")
    r = call(http, tok, {"sql": sql, "params": {"start_date": "2026-07-01", "end_date": "2026-10-01"},
                         "snapshot_id": S, "logical_id": "x", "run_id": "run1"}, path="/v1/execute/sql")
    assert r.status_code == 403


# 8 ---------------------------------------------------------------------------------------
def test_token_bound_to_one_run(stack, http):
    tok = exec_token(stack, "cfo", "run-A")
    assert call(http, tok, body(req(), "run-A")).status_code == 200
    r = call(http, tok, body(req(), "run-B"))
    assert r.status_code == 401 and "different run" in r.json()["detail"]


def test_token_reuse_is_bounded(stack):
    tok = exec_token(stack, "cfo", "run-X")
    core = stack.core
    with pytest.raises(Unauthenticated, match="use limit"):
        for _ in range(20):
            core.cancel(tok, "run-X")  # every run-bound call counts, not only queries


def test_run_query_budget_independent_of_token_limit(stack):
    from bi_agent.executor_service.core import RUN_QUERY_BUDGET, TooMany

    core = stack.core
    with pytest.raises(TooMany, match="run query budget"):
        for i in range(RUN_QUERY_BUDGET + 1):
            tok = exec_token(stack, "cfo", "run-B")  # fresh tokens: the budget is per run, not per token
            core.execute_certified(tok, req(request_id=f"b{i}"), f"q{i}", "run-B")


# 9 ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("sql", [
    "SELECT set_config('app.user_id', 'cfo@bank.example', false)",
    f"SELECT r.state_code FROM analytics_{S}.dim_region AS r; SET ROLE cfo",
])
def test_session_context_manipulation_rejected(stack, http, sql):
    tok = exec_token(stack, "ca_rm", "run1")
    r = call(http, tok, {"sql": sql, "params": {}, "snapshot_id": S, "logical_id": "x", "run_id": "run1"},
             path="/v1/execute/sql")
    assert r.status_code == 403


# 10 --------------------------------------------------------------------------------------
def test_concurrent_differencing_attack_blocked(stack):
    """Two queries that differ only by a 4-customer group, sent in parallel: exactly one is released."""
    core = stack.core
    base = req(filters=(Filter(dimension="state_code", op=FilterOp.IN, values=("NV",)),
                        Filter(dimension="product", op=FilterOp.IN, values=("Travel Card",))))
    a = base.model_copy(update={"request_id": "a", "filters": base.filters + (
        Filter(dimension="customer_segment", op=FilterOp.IN, values=("mass", "premium")),)})
    b = base.model_copy(update={"request_id": "b", "filters": base.filters + (
        Filter(dimension="customer_segment", op=FilterOp.IN, values=("mass",)),)})
    outcomes: list[str] = []
    barrier = threading.Barrier(2)

    def run(r, name):
        tok = exec_token(stack, "cfo", f"run-{name}")
        barrier.wait()
        try:
            core.execute_certified(tok, r, "q", f"run-{name}")
            outcomes.append("released")
        except Forbidden:
            outcomes.append("refused")

    ts = [threading.Thread(target=run, args=(a, "a")), threading.Thread(target=run, args=(b, "b"))]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert sorted(outcomes) == ["refused", "released"]


# 11 --------------------------------------------------------------------------------------
def test_fraud_case_outside_scope_rejected(stack, http):
    case = req(domain="fraud", metric_id="case_fraud_loss", metric_version="v1", case_id="CASE-2077",
               start="2026-07-01", end_exclusive="2026-10-01")
    assert call(http, exec_token(stack, "fraud", "run1"), body(case, "run1")).status_code == 403  # not assigned
    assert call(http, exec_token(stack, "cfo", "run2"), body(case, "run2")).status_code == 403   # wrong role
    # v1.2.2: case_id on the aggregate metric no longer bypasses disclosure control
    agg = req(domain="fraud", metric_id="fraud_loss", metric_version="v1", case_id="CASE-1042")
    assert call(http, exec_token(stack, "fraud", "run4"), body(agg, "run4")).status_code == 403
    ok = case.model_copy(update={"case_id": "CASE-1042"})
    r = call(http, exec_token(stack, "fraud", "run3"), body(ok, "run3"))
    assert r.status_code == 200


def test_case_data_isolated_in_data_layer(stack):
    """The RLS view itself returns only the requested, assigned case - not just an authz check."""
    from bi_agent.security.authz import DEMO_PRINCIPALS

    db, p = stack.core.db, DEMO_PRINCIPALS["fraud"]
    sql = (f"SELECT c.case_id AS case_id, SUM(c.confirmed_loss_usd) AS v FROM analytics_{S}.fact_fraud_case_alerts "
           "AS c GROUP BY 1")
    own = db.run(p, sql, {}, S, logical_id="iso1", case_id="CASE-1042", idempotent=False)
    assert {r["case_id"] for r in own.rows} == {"CASE-1042"}
    other = db.run(p, sql, {}, S, logical_id="iso2", case_id="CASE-2077", idempotent=False)  # unassigned
    assert other.rows == []
    none = db.run(p, sql, {}, S, logical_id="iso3", idempotent=False)  # no case context
    assert none.rows == []


# 12 --------------------------------------------------------------------------------------
def test_report_worker_has_no_data_path():
    src = (Path(__file__).resolve().parents[1] / "src/bi_agent/report_worker.py").read_text()
    imported = {n.names[0].name if isinstance(n, ast.Import) else n.module
                for n in ast.walk(ast.parse(src)) if isinstance(n, (ast.Import, ast.ImportFrom))}
    assert not any(m and ("duckdb" in m or "executor" in m or "psycopg" in m) for m in imported)


# 13 --------------------------------------------------------------------------------------
def test_permission_revocation_enforced_on_result_retrieval(stack):
    from bi_agent.api.app import create_app

    client = TestClient(create_app(stack, sync=True))
    tok = stack.idp.login("risk")
    H = {"Authorization": f"Bearer {tok}"}
    conv = client.post("/v1/conversations", headers=H).json()["conversation_id"]
    run = client.post(f"/v1/conversations/{conv}/turns", headers={**H, "Idempotency-Key": uuid.uuid4().hex},
                      json={"question": "Card revenue in California for Q3 2026", "conversation_version": 0}).json()
    res = client.get(f"/v1/runs/{run['run_id']}", headers=H).json()
    rep = client.post("/v1/reports", headers=H, json={"result_ids": [res["result"]["result_id"]]}).json()
    stack.core.directory.update("risk@bank.example", allowed_states=frozenset({"TX"}))  # scope changed
    assert client.get(f"/v1/runs/{run['run_id']}", headers=H).status_code == 403
    assert client.get(f"/v1/reports/{rep['report_id']}", headers=H).status_code == 403
    assert client.post("/v1/reports", headers=H, json={"result_ids": [res["result"]["result_id"]]}).status_code == 403
    stack.core.directory.revoke("risk@bank.example")  # access removed entirely
    assert client.get(f"/v1/conversations/{conv}", headers=H).status_code == 401


# 14 --------------------------------------------------------------------------------------
def test_duplicate_execution_prevented(stack):
    core = stack.core
    tok = exec_token(stack, "cfo", "run-dup")
    first = core.execute_certified(tok, req(request_id="d1"), "same-logical", "run-dup")
    second = core.execute_certified(tok, req(request_id="d1"), "same-logical", "run-dup")
    assert first.query_id == second.query_id and (second.replayed or second.cached)
    executed = [e for e in core.audit.events if e["kind"] == "query.executed" and e["data"]["run_id"] == "run-dup"]
    assert sum(1 for e in executed if not e["data"]["cached"]) == 1


# extra -------------------------------------------------------------------------------------
def test_user_tokens_never_reach_graph_state_or_prompts(chat, agent):
    c = chat()
    c.ask("Card revenue in California for Q3 2026")
    run_id = c.c.turns[-1].run_id
    state = agent.graph.get_state({"configurable": {"thread_id": run_id}}).values
    assert "eyJ" not in str(state)  # no JWT in checkpoints
    assert not agent._tokens  # executor token dropped after the run


def test_api_token_cannot_be_exchanged_without_client_credentials(stack):
    tok = stack.idp.login("cfo")
    with pytest.raises(PermissionError):
        stack.idp.exchange(tok, "bi-agent-api", "wrong-secret", "run1")
    with pytest.raises(PermissionError):
        stack.idp.exchange(stack.idp._mint(CFO, "other-app", 60), "bi-agent-api", "dev-api-secret", "run1")
    assert API_AUDIENCE != EXECUTOR_AUDIENCE
