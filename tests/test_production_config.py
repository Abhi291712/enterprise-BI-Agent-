"""v1.2.2: production mode fails closed - no demo login, no weak secrets, no local fallbacks."""

import pytest

from bi_agent.config import InsecureConfiguration, secret
from bi_agent.identity.idp import IdentityProvider, create_idp_app
from bi_agent.stack import build_executor_core, build_from_env, build_local

STRONG = "x" * 40


@pytest.fixture
def prod(monkeypatch):
    monkeypatch.setenv("BI_AGENT_ENV", "production")
    for k in ("BI_AGENT_IDP_URL", "BI_AGENT_EXECUTOR_URL", "BI_AGENT_API_CLIENT_SECRET",
              "BI_AGENT_EXECUTOR_SERVICE_SECRET"):
        monkeypatch.delenv(k, raising=False)
    return monkeypatch


def test_demo_idp_and_username_login_disabled(prod):
    with pytest.raises(InsecureConfiguration):
        IdentityProvider()
    with pytest.raises(InsecureConfiguration):
        create_idp_app()


def test_no_single_process_fallback(prod):
    with pytest.raises(InsecureConfiguration):
        build_local()
    with pytest.raises(InsecureConfiguration, match="BI_AGENT_IDP_URL"):
        build_from_env()


def test_api_rejects_demo_secrets_and_plain_http(prod):
    prod.setenv("BI_AGENT_IDP_URL", "https://idp.bank.example")
    prod.setenv("BI_AGENT_EXECUTOR_URL", "http://executor.bi-agent.internal:8100")
    prod.setenv("BI_AGENT_API_CLIENT_SECRET", "demo-api-client-secret")
    prod.setenv("BI_AGENT_EXECUTOR_SERVICE_SECRET", STRONG)
    with pytest.raises(InsecureConfiguration, match="demo or weak"):
        build_from_env()
    prod.setenv("BI_AGENT_API_CLIENT_SECRET", STRONG)
    prod.setenv("BI_AGENT_IDP_URL", "http://idp.bank.example")
    with pytest.raises(InsecureConfiguration, match="https"):
        build_from_env()


def test_executor_requires_shared_postgres_store(prod):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate().public_key()
    with pytest.raises(InsecureConfiguration, match="postgresql"):
        build_executor_core(key, None, None)
    with pytest.raises(InsecureConfiguration, match="postgresql"):
        build_executor_core(key, None, "sqlite:///Z:/no/such/dir/x.db")  # never opened: rejected first


def test_secret_rules(prod):
    prod.setenv("S", "short")
    with pytest.raises(InsecureConfiguration):
        secret("S")
    prod.setenv("S", STRONG)
    assert secret("S") == STRONG


def test_development_defaults_still_work(monkeypatch):
    monkeypatch.delenv("BI_AGENT_ENV", raising=False)
    assert build_local().idp is not None
