import uuid

import pytest
from fastapi.testclient import TestClient

from bi_agent.api.app import create_app
from bi_agent.identity.idp import DEMO_USERS

TOKENS: dict[str, str] = {}


@pytest.fixture()
def client(stack):
    TOKENS.clear()
    TOKENS.update({u: stack.idp.login(u) for u in DEMO_USERS})
    return TestClient(create_app(stack, sync=True))


def H(user, key=True):
    h = {"Authorization": f"Bearer {TOKENS[user]}"}
    if key:
        h["Idempotency-Key"] = uuid.uuid4().hex
    return h


def new_conv(client, user="cfo"):
    r = client.post("/v1/conversations", headers=H(user, key=False))
    assert r.status_code == 201
    return r.json()["conversation_id"]


def ask(client, conv, q, version, user="cfo", headers=None):
    return client.post(f"/v1/conversations/{conv}/turns", headers=headers or H(user),
                       json={"question": q, "conversation_version": version})


def test_turn_lifecycle_and_run_result(client):
    conv = new_conv(client)
    r = ask(client, conv, "Show credit card revenue in California for Q3 2026", 0)
    assert r.status_code == 202
    run = client.get(f"/v1/runs/{r.json()['run_id']}", headers=H("cfo", False)).json()
    assert run["status"] == "succeeded" and "$17.6M" in run["result"]["text"]
    assert run["result"]["evidence"]["snapshot_id"] == "v2026q3_1"
    chips = client.get(f"/v1/conversations/{conv}", headers=H("cfo", False)).json()["active_context"]
    assert any(c.get("label") == "CA" and c["removable"] for c in chips)


def test_idempotency_key_required_and_replayed(client):
    conv = new_conv(client)
    bad = client.post(f"/v1/conversations/{conv}/turns", headers=H("cfo", key=False),
                      json={"question": "Card revenue Q3 2026", "conversation_version": 0})
    assert bad.status_code == 400
    h = H("cfo")
    a = ask(client, conv, "Card revenue in California for Q3 2026", 0, headers=h)
    b = ask(client, conv, "Card revenue in California for Q3 2026", 0, headers=h)
    assert a.status_code == 202 and b.status_code == 200 and b.json()["replayed"]
    assert a.json()["turn_id"] == b.json()["turn_id"]


def test_stale_version_gets_409(client):
    conv = new_conv(client)
    ask(client, conv, "Card revenue in California for Q3 2026", 0)
    r = ask(client, conv, "Card revenue in Texas for Q3 2026", 0)
    assert r.status_code == 409 and r.json()["conversation_version"] == 1


def test_other_users_cannot_see_runs_or_conversations(client):
    conv = new_conv(client)
    run_id = ask(client, conv, "Card revenue in California for Q3 2026", 0).json()["run_id"]
    assert client.get(f"/v1/runs/{run_id}", headers=H("analyst", False)).status_code == 404
    assert client.get(f"/v1/runs/{run_id}/events", headers=H("analyst", False)).status_code == 404
    assert client.get(f"/v1/conversations/{conv}", headers=H("analyst", False)).status_code == 404
    assert ask(client, conv, "Card revenue", 1, user="analyst").status_code == 404


def test_sse_replay_with_last_event_id(client):
    conv = new_conv(client)
    run_id = ask(client, conv, "Card revenue in California for Q3 2026", 0).json()["run_id"]
    with client.stream("GET", f"/v1/runs/{run_id}/events", headers=H("cfo", False)) as s:
        body = "".join(s.iter_text())
    assert "event: turn.accepted" in body and "event: response.completed" in body
    assert "event: query.running" in body and "event: query.completed" in body
    with client.stream("GET", f"/v1/runs/{run_id}/events", headers={**H("cfo", False), "Last-Event-ID": "2"}) as s:
        tail = "".join(s.iter_text())
    assert "turn.accepted" not in tail and "response.completed" in tail


def test_resume_clarification(client):
    conv = new_conv(client)
    ask(client, conv, "Card revenue in California for Q3 2026", 0)
    q = ask(client, conv, "Include Texas", 1).json()
    run = client.get(f"/v1/runs/{q['run_id']}", headers=H("cfo", False)).json()
    assert run["status"] == "clarification"
    r = client.post(f"/v1/runs/{q['run_id']}/resume", headers=H("cfo"),
                    json={"answer": "side by side", "conversation_version": 2})
    assert r.status_code == 202
    res = client.get(f"/v1/runs/{r.json()['run_id']}", headers=H("cfo", False)).json()
    assert res["status"] == "succeeded" and "TX" in res["result"]["text"]


def test_undo_endpoint(client):
    conv = new_conv(client)
    ask(client, conv, "Card revenue in California for Q3 2026", 0)
    ask(client, conv, "Exclude premium customers", 1)
    r = client.post(f"/v1/conversations/{conv}/undo", headers=H("cfo"), json={"conversation_version": 2})
    assert r.status_code == 202
    res = client.get(f"/v1/runs/{r.json()['run_id']}", headers=H("cfo", False)).json()
    assert res["status"] == "succeeded" and "premium" not in res["result"]["text"]


def test_feedback_review_and_publish(client, stack):
    conv = new_conv(client, "analyst")
    run = ask(client, conv, "Card revenue in California for Q3 2026", 0, user="analyst").json()
    turn_id = run["turn_id"]
    fb = client.post("/v1/feedback", headers=H("analyst", False), json={
        "turn_id": turn_id, "rating": -1, "comment": "should be grouped by product",
        "corrected_question": "California card revenue by product Q3 2026",
        "corrected_sql": "SELECT p.product_name, SUM(f.net_revenue_usd) AS value FROM "
                         "analytics_v2026q3_1.fact_daily_card_revenue AS f JOIN analytics_v2026q3_1.dim_product AS p "
                         "ON f.product_id = p.product_id GROUP BY 1"})
    assert fb.status_code == 201
    fid = fb.json()["feedback_id"]
    # the submitter has no reviewer role, so cannot approve their own correction
    own = client.post(f"/v1/feedback/{fid}/review", headers=H("analyst", False), json={"approve": True})
    assert own.status_code == 403
    ok = client.post(f"/v1/feedback/{fid}/review", headers=H("risk", False), json={"approve": True})
    assert ok.status_code == 200 and ok.json()["state"] == "approved"
    pub = client.post(f"/v1/feedback/{fid}/publish", headers=H("risk", False))
    assert pub.status_code == 200 and pub.json()["state"] == "published"
    assert any(d.kind == "example" for d in stack.agent.retriever.docs)
    # feedback can only target your own successful turns
    assert client.post("/v1/feedback", headers=H("cfo", False),
                       json={"turn_id": turn_id, "rating": 1}).status_code == 404


def test_feedback_with_unsafe_sql_cannot_be_approved(client):
    conv = new_conv(client, "analyst")
    turn_id = ask(client, conv, "Card revenue in California for Q3 2026", 0, user="analyst").json()["turn_id"]
    fid = client.post("/v1/feedback", headers=H("analyst", False), json={
        "turn_id": turn_id, "rating": -1, "corrected_question": "x",
        "corrected_sql": "SELECT set_config('app.user','cfo',false)"}).json()["feedback_id"]
    r = client.post(f"/v1/feedback/{fid}/review", headers=H("risk", False), json={"approve": True})
    assert r.status_code == 422


def test_report_requires_separate_approver(client):
    conv = new_conv(client, "risk")
    run_id = ask(client, conv, "Card revenue in California for Q3 2026", 0, user="risk").json()["run_id"]
    res = client.get(f"/v1/runs/{run_id}", headers=H("risk", False)).json()
    rid = res["result"]["result_id"]
    rep = client.post("/v1/reports", headers=H("risk", False), json={"result_ids": [rid]})
    assert rep.status_code == 201
    rep_id = rep.json()["report_id"]
    assert client.post(f"/v1/reports/{rep_id}/approval", headers=H("risk", False),
                       json={"approve": True}).status_code == 403  # self-approval
    assert client.post(f"/v1/reports/{rep_id}/approval", headers=H("analyst", False),
                       json={"approve": True}).status_code == 403  # not an approver
    ok = client.post(f"/v1/reports/{rep_id}/approval", headers=H("cfo", False), json={"approve": True})
    assert ok.status_code == 200 and ok.json()["state"] == "approved"
    html = client.get(f"/v1/reports/{rep_id}", headers=H("risk", False)).text
    assert "Approved by" in html and "DRAFT" not in html
    # someone else's results cannot be put in your report
    assert client.post("/v1/reports", headers=H("analyst", False), json={"result_ids": [rid]}).status_code == 403


def test_delete_conversation_keeps_audit(client, stack):
    agent = stack.agent
    conv = new_conv(client)
    ask(client, conv, "Card revenue in California for Q3 2026", 0)
    n = len(agent.audit.events)
    assert client.delete(f"/v1/conversations/{conv}", headers=H("cfo", False)).status_code == 204
    assert client.get(f"/v1/conversations/{conv}", headers=H("cfo", False)).status_code == 404
    assert len(agent.audit.events) == n + 1 and agent.audit.verify()


def test_missing_or_garbage_token_rejected(client):
    assert client.post("/v1/conversations").status_code == 401
    assert client.post("/v1/conversations", headers={"Authorization": "Bearer not-a-jwt"}).status_code == 401


def test_demo_login_via_mounted_idp(client):
    r = client.post("/idp/token", json={"username": "cfo"})
    assert r.status_code == 200
    tok = r.json()["access_token"]
    assert client.post("/v1/conversations", headers={"Authorization": f"Bearer {tok}"}).status_code == 201


def test_me_and_report_list_for_ui(client):
    me = client.get("/v1/me", headers=H("west_rm", False)).json()
    assert me["allowed_states"] == ["AZ", "CA", "NV"] and "regional_manager" in me["roles"]
    conv = new_conv(client, "west_rm")
    q = ask(client, conv, "Card revenue in California for Q3 2026", 0, user="west_rm").json()
    rid = client.get(f"/v1/runs/{q['run_id']}", headers=H("west_rm", False)).json()["result"]["result_id"]
    rep = client.post("/v1/reports", headers=H("west_rm", False), json={"result_ids": [rid], "title": "CA Q3"}).json()
    mine = client.get("/v1/reports", headers=H("west_rm", False)).json()["reports"]
    assert [r["relation"] for r in mine if r["report_id"] == rep["report_id"]] == ["mine"]
    inbox = client.get("/v1/reports", headers=H("cfo", False)).json()["reports"]
    assert any(r["report_id"] == rep["report_id"] and r["relation"] == "to_review" for r in inbox)
    assert not client.get("/v1/reports", headers=H("analyst", False)).json()["reports"]  # no access
