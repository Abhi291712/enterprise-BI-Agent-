"""Executor service entry point: `uvicorn bi_agent.executor_service.main:app --port 8100`.

Fetches the IdP public key at startup (it never sees the signing key) and owns the
warehouse connection and entitlement directory.
"""

import os
import time

import httpx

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


core = build_executor_core(_public_key(os.environ["BI_AGENT_IDP_URL"]), os.environ.get("BI_AGENT_DB"))
app = create_executor_app(core)
