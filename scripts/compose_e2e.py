"""End-to-end check against the running Docker Compose stack (used by CI).

Usage: docker compose up -d --build --wait && python scripts/compose_e2e.py

Verifies, through the public ports only:
1. demo login at the IdP, then a real question through API -> token exchange -> executor
   replica (shared PostgreSQL security store) -> answer with numbers;
2. a scope violation is refused end to end;
3. a differencing attack across two turns is refused (shared privacy history);
4. the executor is NOT reachable from the host.
"""

from __future__ import annotations

import os
import sys
import time
import uuid

import httpx

API = os.environ.get("API_URL", "http://127.0.0.1:8000")
IDP = os.environ.get("IDP_URL", "http://127.0.0.1:8090")


def login(user: str) -> dict:
    tok = httpx.post(f"{IDP}/token", json={"username": user}, timeout=10).json()["access_token"]
    return {"Authorization": f"Bearer {tok}"}


def ask(h: dict, conv: dict, question: str) -> dict:
    r = httpx.post(f"{API}/v1/conversations/{conv['conversation_id']}/turns", timeout=30,
                   headers={**h, "Idempotency-Key": uuid.uuid4().hex},
                   json={"question": question, "conversation_version": conv["conversation_version"]})
    r.raise_for_status()
    run_id = r.json()["run_id"]
    for _ in range(120):
        run = httpx.get(f"{API}/v1/runs/{run_id}", headers=h, timeout=10).json()
        if run["status"] not in ("accepted", "queued", "running"):
            c = httpx.get(f"{API}/v1/conversations/{conv['conversation_id']}", headers=h, timeout=10).json()
            conv["conversation_version"] = c["conversation_version"]
            return run
        time.sleep(0.5)
    raise AssertionError(f"run {run_id} did not finish")


def check(cond: bool, msg: str) -> None:
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        sys.exit(1)


def main() -> None:
    h = login("cfo")
    conv = httpx.post(f"{API}/v1/conversations", headers=h, timeout=10).json()
    run = ask(h, conv, "What was card revenue in California for Q3 2026?")
    text = ((run.get("result") or {}).get("text") or "")
    check(run["status"] == "succeeded" and "$" in text, f"certified answer through the executor: {text[:90]!r}")

    hr = login("ca_rm")
    c2 = httpx.post(f"{API}/v1/conversations", headers=hr, timeout=10).json()
    run = ask(hr, c2, "What was card revenue in Texas for Q3 2026?")
    check(run["status"] in ("rejected", "failed"), f"out-of-scope state refused (status={run['status']})")

    c3 = httpx.post(f"{API}/v1/conversations", headers=h, timeout=10).json()
    ask(h, c3, "Card revenue in Nevada for Q3 2026 for travel card")
    run = ask(h, c3, "Exclude premium customers")
    msg = str((run.get("result") or {}).get("message", ""))
    check(run["status"] in ("rejected", "failed") and "group under" in msg,
          f"differencing attack refused via the shared privacy history: {msg!r}")

    try:
        httpx.get("http://127.0.0.1:8100/health", timeout=2)
        reachable = True
    except httpx.HTTPError:
        reachable = False
    check(not reachable, "executor not reachable from the host")
    print("compose e2e: all checks passed")


if __name__ == "__main__":
    main()
