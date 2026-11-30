"""Entitlement directory owned by the executor (the trusted authorization source).

Permissions are resolved from the verified token SUBJECT only - never from anything the
caller sends. In AWS this is IAM Identity Center group membership mapped to Redshift roles.

v1.2.3: entitlements and permission versions live in the SHARED security store, so a
revocation or scope change on one replica takes effect on every replica immediately and
survives restarts. Demo principals are seeded only if absent (development).
"""

from __future__ import annotations

from bi_agent.executor_service.store import SecurityStore
from bi_agent.security.authz import DEMO_PRINCIPALS, Principal


class NotEntitled(PermissionError):
    pass


def _to_dict(p: Principal) -> dict:
    def s(v):
        return sorted(v) if v is not None else None
    return {"user_id": p.user_id, "roles": sorted(p.roles), "allowed_states": s(p.allowed_states),
            "allowed_products": s(p.allowed_products), "fraud_cases": sorted(p.fraud_cases),
            "permission_version": p.permission_version, "approver": p.approver}


def _from_dict(d: dict) -> Principal:
    def f(v):
        return frozenset(v) if v is not None else None
    return Principal(d["user_id"], frozenset(d["roles"]), f(d["allowed_states"]), f(d["allowed_products"]),
                     frozenset(d["fraud_cases"]), int(d["permission_version"]), bool(d["approver"]))


class EntitlementDirectory:
    def __init__(self, store: SecurityStore, seed: dict[str, Principal] | None = None):
        self.store = store
        for p in (seed if seed is not None else {p.user_id: p for p in DEMO_PRINCIPALS.values()}).values():
            store.entitlement_put(p.user_id, _to_dict(p), active=True, only_if_absent=True)

    def resolve(self, sub: str) -> Principal:
        row = self.store.entitlement_get(sub)
        if row is None or not row[2] or row[0] is None:
            raise NotEntitled("no active entitlements for this identity")
        return _from_dict(row[0])

    def revoke(self, sub: str) -> None:
        self.store.entitlement_put(sub, None, active=False)

    def update(self, sub: str, **changes) -> Principal:
        """Change scope/roles; always bumps permission_version so caches and results go stale."""
        current = _to_dict(self.resolve(sub))
        for k, v in changes.items():
            current[k] = sorted(v) if isinstance(v, (set, frozenset)) else v
        version = self.store.entitlement_put(sub, current, active=True)
        return _from_dict({**current, "permission_version": version})
