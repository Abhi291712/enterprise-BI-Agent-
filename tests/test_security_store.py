"""Shared security store: atomicity across PROCESSES, restart durability, both backends.

SQLite runs everywhere. PostgreSQL runs when BI_AGENT_TEST_POSTGRES_URL is set (CI service).
"""

import multiprocessing as mp
import os
import time
import uuid

import pytest

from bi_agent.executor_service.store import InProgress, Refused, open_store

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
    assert s1.ledger_begin(key) is None
    s1.ledger_complete(key, {"rows": [1]})
    del s1
    s2 = open_store(url)  # "restarted replica"
    assert s2.history(principal) == [{"a": 1}]
    assert s2.ledger_begin(key) == {"rows": [1]}


def test_ledger_claims_and_abort(url):
    s = open_store(url)
    key = f"k-{uuid.uuid4().hex}"
    assert s.ledger_begin(key) is None
    with pytest.raises(InProgress):
        s.ledger_begin(key)  # same logical query running elsewhere
    s.ledger_abort(key)
    assert s.ledger_begin(key) is None  # retake after failure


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
