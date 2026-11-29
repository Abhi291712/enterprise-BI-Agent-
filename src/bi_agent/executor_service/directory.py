"""Entitlement directory owned by the executor (the trusted authorization source).

Permissions are resolved from the verified token SUBJECT only - never from anything the
caller sends. In AWS this is IAM Identity Center group membership mapped to Redshift
roles; here it is an in-memory directory with revocation and versioning so tests can
prove that a permission change takes effect immediately.
"""

from __future__ import annotations

import threading
from dataclasses import replace

from bi_agent.security.authz import DEMO_PRINCIPALS, Principal


class NotEntitled(PermissionError):
    pass


class EntitlementDirectory:
    def __init__(self, principals: dict[str, Principal] | None = None):
        src = principals or {p.user_id: p for p in DEMO_PRINCIPALS.values()}
        self._lock = threading.Lock()
        self._by_sub: dict[str, Principal] = dict(src)

    def resolve(self, sub: str) -> Principal:
        with self._lock:
            p = self._by_sub.get(sub)
        if p is None:
            raise NotEntitled("no active entitlements for this identity")
        return p

    def revoke(self, sub: str) -> None:
        with self._lock:
            self._by_sub.pop(sub, None)

    def update(self, sub: str, **changes) -> Principal:
        """Change scope/roles; always bumps permission_version so caches and results go stale."""
        with self._lock:
            p = self._by_sub[sub]
            new = replace(p, permission_version=p.permission_version + 1, **changes)
            self._by_sub[sub] = new
            return new
