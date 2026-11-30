"""Executor service entry point: `uvicorn bi_agent.executor_service.main:app --port 8100`.

Fetches the IdP public key at startup (it never sees the signing key) and owns the
warehouse connection and entitlement directory.
"""

import os
import threading
import time

import httpx

from bi_agent.config import require_https, required
from bi_agent.executor_service.app import create_executor_app
from bi_agent.identity.tokens import public_key_from_b64
from bi_agent.stack import build_executor_core


def _public_key(url: str):
    for _ in range(30):
        try:
            return public_key_from_b64(httpx.get(f"{url}/public-key", timeout=2).json()["x"])
        except Exception:
            time.sleep(1)
    raise RuntimeError("identity provider unreachable")


idp_url = required("BI_AGENT_IDP_URL")
require_https("BI_AGENT_IDP_URL", idp_url)
core = build_executor_core(_public_key(idp_url), os.environ.get("BI_AGENT_DB"),
                           os.environ.get("BI_AGENT_SECURITY_STORE"))
app = create_executor_app(core)


def _retention_loop(interval_s: float = 3600) -> None:
    """Hourly purge of expired operational state (docs/v1.2.3-hardening.md, retention). Every
    replica may run it; the deletes are idempotent."""
    while True:
        time.sleep(interval_s)
        try:
            core.store.purge()
        except Exception:  # best effort; never take the executor down
            pass


threading.Thread(target=_retention_loop, daemon=True, name="retention").start()
