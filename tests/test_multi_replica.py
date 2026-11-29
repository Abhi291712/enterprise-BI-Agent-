"""Multi-replica executor tests with REAL processes (v1.2.2).

One IdP process + two executor processes sharing one security store (SQLite file locally,
PostgreSQL when BI_AGENT_TEST_POSTGRES_URL is set). Covers concurrent differencing across
replicas, token reuse across replicas, exploratory disclosure over HTTP, and restart recovery.
"""

import os
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

SECRET = "replica-test-service-secret"
CLIENT = "replica-test-client-secret"
S = "v2026q3_1"
A = f"analytics_{S}"


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait(url: str, proc: subprocess.Popen, timeout: float = 60) -> None:
    end = time.time() + timeout
    while time.time() < end:
        if proc.poll() is not None:
            raise RuntimeError(f"process exited: {proc.stdout.read().decode()[-2000:]}")
        try:
            if httpx.get(url, timeout=1).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.3)
    raise RuntimeError(f"{url} did not come up")


def _spawn(module: str, port: int, env: dict) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-m", "uvicorn", module, "--host", "127.0.0.1", "--port", str(port)],
                            env={**os.environ, **env}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


class Cluster:
    def __init__(self, store_url: str):
        self.procs: list[subprocess.Popen] = []
        self.store_url = store_url
        self.idp_port = _port()
        self.idp = f"http://127.0.0.1:{self.idp_port}"
        p = _spawn("bi_agent.identity.main:app", self.idp_port, {"BI_AGENT_API_CLIENT_SECRET": CLIENT})
        self.procs.append(p)
        _wait(f"{self.idp}/public-key", p)
        self.replicas = [self.start_executor() for _ in range(2)]

    def start_executor(self) -> tuple[str, subprocess.Popen]:
        port = _port()
        p = _spawn("bi_agent.executor_service.main:app", port, {
            "BI_AGENT_IDP_URL": self.idp, "BI_AGENT_EXECUTOR_SERVICE_SECRET": SECRET,
            "BI_AGENT_SECURITY_STORE": self.store_url})
        self.procs.append(p)
        url = f"http://127.0.0.1:{port}"
        _wait(f"{url}/health", p)
        return url, p

    def token(self, user: str, run_id: str) -> str:
        session = httpx.post(f"{self.idp}/token", json={"username": user}).json()["access_token"]
        body = {"subject_token": session, "client_id": "bi-agent-api", "client_secret": CLIENT, "run_id": run_id}
        return httpx.post(f"{self.idp}/exchange", json=body).json()["access_token"]

    def call(self, replica: int, path: str, token: str, body: dict) -> httpx.Response:
        url = self.replicas[replica][0]
        return httpx.post(f"{url}{path}", json=body, timeout=60,
                          headers={"Authorization": f"Bearer {token}", "X-Service-Auth": SECRET})

    def close(self) -> None:
        for p in self.procs:
            p.terminate()
        for p in self.procs:
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()


@pytest.fixture(scope="module")
def cluster(tmp_path_factory):
    url = os.environ.get("BI_AGENT_TEST_POSTGRES_URL") or f"sqlite:///{tmp_path_factory.mktemp('sec') / 'sec.db'}"
    c = Cluster(url)
    yield c
    c.close()


def certified(segments, rid):
    return {"request_id": rid, "domain": "card_banking", "metric_id": "net_card_revenue", "metric_version": "v3",
            "start": "2026-07-01", "end_exclusive": "2026-10-01", "snapshot_id": S,
            "filters": [{"dimension": "state_code", "op": "in", "values": ["NV"]},
                        {"dimension": "product", "op": "in", "values": ["Travel Card"]},
                        {"dimension": "customer_segment", "op": "in", "values": segments}]}


def test_concurrent_differencing_across_replicas(cluster):
    """Same user, two replicas, two queries that differ by a 4-customer group: exactly one released."""
    user = "cfo"
    reqs = [(0, certified(["mass", "premium"], "a")), (1, certified(["mass"], "b"))]
    barrier = threading.Barrier(2)

    def go(i):
        replica, body = reqs[i]
        tok = cluster.token(user, f"mr-{i}")
        barrier.wait()
        return cluster.call(replica, "/v1/execute/certified", tok,
                            {"request": body, "logical_id": "q", "run_id": f"mr-{i}"}).status_code

    with ThreadPoolExecutor(2) as pool:
        codes = sorted(pool.map(go, range(2)))
    assert codes == [200, 403]


def test_token_use_limit_spans_replicas(cluster):
    tok = cluster.token("analyst", "tl-1")
    codes = [cluster.call(i % 2, "/v1/cancel", tok, {"run_id": "tl-1"}).status_code for i in range(16)]
    assert codes[:12] == [200] * 12 and set(codes[12:]) == {401}


def test_exploratory_disclosure_over_http(cluster):
    tok = cluster.token("west_rm", "ex-1")
    sql = (f"SELECT r.state_code AS state_code, SUM(f.net_revenue_usd) AS value, 99 AS _population "
           f"FROM {A}.fact_daily_card_revenue AS f JOIN {A}.dim_region AS r ON f.region_id = r.region_id "
           "WHERE f.business_date >= $start_date AND f.business_date < $end_date GROUP BY 1")
    body = {"sql": sql, "params": {"start_date": "2026-07-01", "end_date": "2026-10-01"}, "snapshot_id": S,
            "logical_id": "x", "run_id": "ex-1"}
    r = cluster.call(0, "/v1/execute/sql", tok, body)
    assert r.status_code == 403 and "reserved" in r.json()["detail"]
    body["sql"] = sql.replace(", 99 AS _population", "")
    r = cluster.call(1, "/v1/execute/sql", tok, body)
    assert r.status_code == 200
    states = {row["state_code"] for row in r.json()["rows"]}
    assert states <= {"CA", "NV", "AZ"}  # RLS still applies to exploratory SQL


def test_restart_recovery_replay_and_history(cluster):
    """Run on replica 0, kill it, start a fresh replica: the result replays and history persists."""
    user = "west_rm"
    body = certified(["mass", "affluent", "premium"], "rr")
    tok = cluster.token(user, "rr-1")
    first = cluster.call(0, "/v1/execute/certified", tok, {"request": body, "logical_id": "q", "run_id": "rr-1"})
    assert first.status_code == 200 and not first.json()["replayed"]

    url, proc = cluster.replicas[0]
    proc.kill()
    proc.wait(10)
    cluster.replicas[0] = cluster.start_executor()  # new process, empty memory, same shared store

    again = cluster.call(0, "/v1/execute/certified", tok, {"request": body, "logical_id": "q", "run_id": "rr-1"})
    assert again.status_code == 200 and again.json()["replayed"]  # idempotent across the restart
    assert again.json()["query_id"] == first.json()["query_id"]
    diff = certified(["mass", "affluent"], "rr2")  # differs by the 4-customer premium group
    tok2 = cluster.token(user, "rr-2")
    r = cluster.call(0, "/v1/execute/certified", tok2, {"request": diff, "logical_id": "q", "run_id": "rr-2"})
    assert r.status_code == 403  # differencing history survived the restart
