"""Shared security store: atomicity across PROCESSES, restart durability, both backends.

SQLite runs everywhere. PostgreSQL runs when BI_AGENT_TEST_POSTGRES_URL is set (CI service).
"""

import multiprocessing as mp
import os
import time
import uuid

import pytest

from bi_agent.executor_service.store import InProgress, LeaseLost, Refused, open_store

PG = os.environ.get("BI_AGENT_TEST_POSTGRES_URL")
BACKENDS = ["sqlite"] + (["postgres"] if PG else [])


@pytest.fixture(params=BACKENDS)
def url(request, tmp_path):
    return f"sqlite:///{tmp_path / 'sec.db'}" if request.param == "sqlite" else PG


def _refuse_if_any(history):
    return "already disclosed" if history else None


def _reserve_worker(url, principal, barrier, out):
    store = open_store(url)
    barrier.wait()
    try:
        store.commit_reservation(store.reserve(principal, {"q": os.getpid()}, _refuse_if_any))
        out.put("released")
    except Refused:
        out.put("refused")


def _token_worker(url, jti, n, out):
    store = open_store(url)
    ok = 0
    for _ in range(n):
        try:
            store.use_token(jti, 12, time.time() + 60)
            ok += 1
        except Refused:
            pass
    out.put(ok)


def _run(target, args_list):
    ctx = mp.get_context("spawn")
    out = ctx.Queue()
    procs = [ctx.Process(target=target, args=(*a, out)) for a in args_list]
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)
    return [out.get(timeout=5) for _ in procs]


def test_differencing_reservation_atomic_across_processes(url):
    open_store(url)  # create schema once
    ctx = mp.get_context("spawn")
    barrier = ctx.Barrier(4)
    principal = f"p-{uuid.uuid4().hex}"
    results = _run(_reserve_worker, [(url, principal, barrier)] * 4)
    assert sorted(results) == ["refused"] * 3 + ["released"]


def test_token_use_limit_across_processes(url):
    open_store(url)
    jti = uuid.uuid4().hex
    assert sum(_run(_token_worker, [(url, jti, 10)] * 3)) == 12


def test_state_survives_restart(url):
    s1 = open_store(url)
    principal, key = f"p-{uuid.uuid4().hex}", f"k-{uuid.uuid4().hex}"
    s1.commit_reservation(s1.reserve(principal, {"a": 1}, lambda h: None))
    payload, claim = s1.ledger_begin(key, "A")
    assert payload is None
    s1.ledger_complete(claim, {"rows": [1]})
    del s1
    s2 = open_store(url)  # "restarted replica"
    assert s2.history(principal) == [{"a": 1}]
    assert s2.ledger_begin(key, "B") == ({"rows": [1]}, None)


def test_ledger_claims_and_abort(url):
    s = open_store(url)
    key = f"k-{uuid.uuid4().hex}"
    _, claim = s.ledger_begin(key, "A")
    with pytest.raises(InProgress):
        s.ledger_begin(key, "B")  # same logical query running elsewhere, lease still live
    s.ledger_abort(claim)
    assert s.ledger_begin(key, "B")[1] is not None  # retake after failure


def test_lease_takeover_fences_out_the_old_owner(url):
    """A slow (not crashed) owner whose lease expired can neither renew nor complete."""
    s = open_store(url)
    key = f"k-{uuid.uuid4().hex}"
    _, old = s.ledger_begin(key, "A", lease_s=0.05)
    s.ledger_set_statement(old, "stmt-1")
    time.sleep(0.1)
    _, new = s.ledger_begin(key, "B")
    assert new.fence == old.fence + 1 and new.previous_statement == "stmt-1"  # successor reconciles
    with pytest.raises(LeaseLost):
        s.ledger_heartbeat(old)
    with pytest.raises(LeaseLost):
        s.ledger_complete(old, {"rows": ["stale"]})
    s.ledger_complete(new, {"rows": ["fresh"]})
    assert s.ledger_begin(key, "C")[0] == {"rows": ["fresh"]}


def test_cancel_is_visible_to_every_connection(url):
    a, b = open_store(url), open_store(url)
    run = uuid.uuid4().hex
    assert not b.is_cancelled(run)
    a.request_cancel(run)
    assert b.is_cancelled(run)


def test_statement_budget_and_shared_deadline(url):
    s = open_store(url)
    run = uuid.uuid4().hex
    assert s.consume_statements(run, 3, limit=4, deadline_s=60) > 59
    with pytest.raises(Refused, match="statement budget"):
        s.consume_statements(run, 2, limit=4, deadline_s=60)
    s.consume_statements(run, 1, limit=4, deadline_s=60)
    run2 = uuid.uuid4().hex
    s.consume_statements(run2, 1, limit=10, deadline_s=0.05)
    time.sleep(0.1)
    with pytest.raises(Refused, match="deadline"):
        s.consume_statements(run2, 1, limit=10, deadline_s=0.05)


def test_entitlements_persist_and_version(url):
    s = open_store(url)
    sub = f"u-{uuid.uuid4().hex}"
    assert s.entitlement_put(sub, {"roles": ["a"], "permission_version": 1}, True) == 1
    assert s.entitlement_put(sub, {"roles": ["a"]}, True, only_if_absent=True) == 1  # seeding never overwrites
    assert s.entitlement_put(sub, {"roles": ["b"]}, True) == 2
    s.entitlement_put(sub, None, False)
    body, version, active = open_store(url).entitlement_get(sub)
    assert (body, version, active) == (None, 3, False)


def test_audit_chain_is_shared_and_verifiable(url):
    a, b = open_store(url), open_store(url)
    a.audit_append("x", "p1", {"n": 1})
    b.audit_append("y", "p2", {"n": 2})
    events = a.audit_events()
    assert [e["kind"] for e in events][-2:] == ["x", "y"] and a.audit_verify()


def test_purge_retention(url):
    s = open_store(url)
    s.use_token(f"j-{uuid.uuid4().hex}", 12, time.time() - 10)  # already expired
    out = s.purge()
    assert out["token_uses"] >= 1 and "privacy_history" in out


def test_released_reservation_is_forgotten(url):
    s = open_store(url)
    principal = f"p-{uuid.uuid4().hex}"
    s.release_reservation(s.reserve(principal, {"a": 1}, lambda h: None))
    assert s.history(principal) == []
    s.reserve(principal, {"b": 1}, _refuse_if_any)  # nothing was disclosed, so this is allowed


def test_budgets(url):
    s = open_store(url)
    run, principal = uuid.uuid4().hex, f"p-{uuid.uuid4().hex}"
    for _ in range(3):
        s.consume_budget(run, principal, run_limit=3, principal_limit=5)
    with pytest.raises(Refused, match="run query budget"):
        s.consume_budget(run, principal, run_limit=3, principal_limit=5)
    s.consume_budget("other-run", principal, 3, 5)
    s.consume_budget("other-run", principal, 3, 5)
    with pytest.raises(Refused, match="hourly"):
        s.consume_budget("third-run", principal, 3, 5)
