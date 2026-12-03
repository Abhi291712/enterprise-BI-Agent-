"""Wire the three trust domains.

- local (default): identity provider, executor and API in one process for tests and quick
  demos. The boundaries are still enforced in code (tokens are verified, the agent only
  reaches data through the executor gateway), but a single process is NOT an isolation
  boundary. Use compose / ECS for that.
- distributed: set BI_AGENT_IDP_URL and BI_AGENT_EXECUTOR_URL; the API then talks to the
  separate IdP and executor services over HTTP and holds no signing key and no database.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from bi_agent.config import InsecureConfiguration, forbid_demo, is_production, require_https, secret
from bi_agent.executor_service.client import ExecutorGateway, HttpGateway, LocalGateway
from bi_agent.executor_service.core import ExecutorCore
from bi_agent.executor_service.store import open_store
from bi_agent.identity.broker import HttpBroker, LocalBroker, TokenBroker
from bi_agent.identity.idp import IdentityProvider
from bi_agent.identity.tokens import EXECUTOR_AUDIENCE, TokenVerifier
from bi_agent.llm.base import LLMClient
from bi_agent.llm.rule_based import RuleBasedLLM
from bi_agent.orchestration.workflow import Agent
from bi_agent.session import UserSession
from bi_agent.warehouse.seed import seed


@dataclass
class Stack:
    agent: Agent
    broker: TokenBroker
    gateway: ExecutorGateway
    idp: IdentityProvider | None = None
    core: ExecutorCore | None = None

    def session(self, username: str) -> UserSession:
        """Log in through the IdP (demo) and resolve entitlements through the executor."""
        if self.idp is None:
            raise RuntimeError("demo login needs the local identity provider")
        token = self.idp.login(username)
        claims = self.broker.verify_session(token)
        principal = self.gateway.whoami(self.broker.exchange(token, f"whoami-{claims.jti[:16]}"))
        return UserSession(principal, token, self.broker)


def build_executor_core(idp_public_key, db_path: str | None = None, store_url: str | None = None) -> ExecutorCore:
    # Fail closed BEFORE touching any store: a rejected configuration must not open or create files.
    if is_production() and not (store_url or "").startswith(("postgresql://", "postgres://")):
        raise InsecureConfiguration("production requires BI_AGENT_SECURITY_STORE=postgresql://... (shared store)")
    store = open_store(store_url) if store_url else None
    return ExecutorCore(seed(db_path or ":memory:"), TokenVerifier(idp_public_key, EXECUTOR_AUDIENCE), store=store)


def build_local(llm: LLMClient | None = None) -> Stack:
    forbid_demo("the single-process local stack")
    idp = IdentityProvider()
    core = build_executor_core(idp.public_key)
    gateway = LocalGateway(core)
    broker = LocalBroker(idp)
    return Stack(Agent(gateway, llm or RuleBasedLLM()), broker, gateway, idp, core)


def build_from_env(llm: LLMClient | None = None) -> Stack:
    idp_url, exec_url = os.environ.get("BI_AGENT_IDP_URL"), os.environ.get("BI_AGENT_EXECUTOR_URL")
    if not (idp_url and exec_url):
        if is_production():
            raise InsecureConfiguration("production requires BI_AGENT_IDP_URL and BI_AGENT_EXECUTOR_URL")
        return build_local(llm)
    require_https("BI_AGENT_IDP_URL", idp_url)
    broker = HttpBroker(idp_url, "bi-agent-api", secret("BI_AGENT_API_CLIENT_SECRET"))
    gateway = HttpGateway(exec_url, secret("BI_AGENT_EXECUTOR_SERVICE_SECRET"))
    return Stack(Agent(gateway, llm or RuleBasedLLM()), broker, gateway)
