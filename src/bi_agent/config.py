"""Deployment mode and fail-closed production configuration (v1.2.2).

`BI_AGENT_ENV=production` turns every demo convenience into a startup error:

- the demo identity provider (username-only `/token`) refuses to start;
- the API never mounts an in-process IdP and never falls back to the single-process stack;
- service secrets must be set, at least 32 characters and not a known demo value;
- the executor requires a PostgreSQL security store (shared across replicas) and an
  https identity-provider URL.

Production identity is an enterprise IdP federated into IAM Identity Center; this repo
does not implement that integration (see docs/v1.2.2-security-hardening.md). Until it is
wired in, production mode cannot start with the demo IdP - by design.
"""

from __future__ import annotations

import os

DEMO_SECRETS = {"dev-api-secret", "demo-api-client-secret", "demo-executor-service-secret", "test-secret",
                "changeme", "secret"}
MIN_SECRET_LEN = 32


class InsecureConfiguration(RuntimeError):
    pass


def is_production() -> bool:
    return os.environ.get("BI_AGENT_ENV", "development").lower() == "production"


def secret(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, "")
    if is_production():
        if not value:
            raise InsecureConfiguration(f"{name} must be set in production")
        if value in DEMO_SECRETS or len(value) < MIN_SECRET_LEN:
            raise InsecureConfiguration(f"{name} is a demo or weak value (need >= {MIN_SECRET_LEN} chars)")
        return value
    return value or (default or "")


def required(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise InsecureConfiguration(f"{name} must be set")
    return value


def require_https(name: str, value: str) -> None:
    if is_production() and not value.startswith("https://"):
        raise InsecureConfiguration(f"{name} must use https in production")


def forbid_demo(component: str) -> None:
    if is_production():
        raise InsecureConfiguration(f"{component} is a development-only component and is disabled in production")
