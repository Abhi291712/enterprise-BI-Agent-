"""Agent-side gateway to the executor.

`HttpGateway` talks to the separate executor service (docker-compose / ECS). `LocalGateway`
calls the same `ExecutorCore` in-process for tests and single-process development, but
still goes through token verification and every executor check - there is no shortcut
path that skips enforcement.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Protocol

import httpx

from bi_agent.contracts import AnalyticalRequest, ProposalRejected
from bi_agent.executor import QueryCancelled, QueryTimeout
from bi_agent.executor_service.core import ExecResult, ExecutorCore, ExecutorError, Forbidden, Gone, Unauthenticated
from bi_agent.security.authz import Principal


class AccessDenied(ProposalRejected):
    """Executor refused (authorization, disclosure, forbidden SQL, identity). Never retried."""


@dataclass
class SnapshotMeta:
    latest: str
    watermark: date


def principal_from_whoami(d: dict) -> Principal:
    return Principal(
        user_id=d["sub"], roles=frozenset(d["roles"]),
        allowed_states=frozenset(d["allowed_states"]) if d["allowed_states"] is not None else None,
        allowed_products=frozenset(d["allowed_products"]) if d["allowed_products"] is not None else None,
        fraud_cases=frozenset(d["fraud_cases"]), permission_version=d["permission_version"], approver=d["approver"],
    )


class ExecutorGateway(Protocol):
    def whoami(self, token: str) -> Principal: ...
    def snapshots(self) -> SnapshotMeta: ...
    def snapshot_published(self, snapshot_id: str) -> bool: ...
    def snapshot_watermark(self, snapshot_id: str) -> date | None: ...
    def certified(self, token: str, req: AnalyticalRequest, logical_id: str, run_id: str) -> ExecResult: ...
    def sql(self, token: str, sql: str, params: dict, snapshot_id: str, logical_id: str, run_id: str) -> ExecResult: ...
    def cancel(self, token: str, run_id: str) -> bool: ...


def _map(e: ExecutorError) -> Exception:
    if isinstance(e, (Forbidden, Unauthenticated)):
        return AccessDenied(str(e))
    if isinstance(e, Gone):
        return ProposalRejected(str(e))
    return ProposalRejected(str(e))


class LocalGateway:
    def __init__(self, core: ExecutorCore):
        self.core = core

    def whoami(self, token: str) -> Principal:
        try:
            return principal_from_whoami(self.core.whoami(token))
        except ExecutorError as e:
            raise _map(e) from None

    def snapshots(self) -> SnapshotMeta:
        s = self.core.snapshots()
        return SnapshotMeta(s["latest"], date.fromisoformat(s["watermark"]))

    def snapshot_published(self, snapshot_id: str) -> bool:
        return self.core.snapshot_info(snapshot_id)["published"]

    def snapshot_watermark(self, snapshot_id: str) -> date | None:
        wm = self.core.snapshot_info(snapshot_id)["watermark"]
        return date.fromisoformat(wm) if wm else None

    def certified(self, token, req, logical_id, run_id) -> ExecResult:
        try:
            return self.core.execute_certified(token, req, logical_id, run_id)
        except ExecutorError as e:
            raise _map(e) from None

    def sql(self, token, sql, params, snapshot_id, logical_id, run_id) -> ExecResult:
        try:
            return self.core.execute_sql(token, sql, params, snapshot_id, logical_id, run_id)
        except ExecutorError as e:
            raise _map(e) from None

    def cancel(self, token: str, run_id: str) -> bool:
        try:
            return self.core.cancel(token, run_id)
        except ExecutorError:
            return False


class HttpGateway:
    def __init__(self, base_url: str, service_secret: str, timeout: float = 40.0):
        self._http = httpx.Client(base_url=base_url, timeout=timeout, headers={"X-Service-Auth": service_secret})

    def _call(self, method: str, path: str, token: str | None = None, json: dict | None = None) -> dict:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        r = self._http.request(method, path, headers=headers, json=json)
        if r.status_code in (401, 403):
            raise AccessDenied(r.json().get("detail", "denied"))
        if r.status_code == 504:
            raise QueryTimeout(r.json().get("detail", "timeout"))
        if r.status_code == 499:
            raise QueryCancelled(r.json().get("detail", "cancelled"))
        if r.status_code >= 400:
            raise ProposalRejected(r.json().get("detail", f"executor error {r.status_code}"))
        return r.json()

    @staticmethod
    def _result(d: dict) -> ExecResult:
        rows = []
        for r in d["rows"]:
            r = dict(r)
            if isinstance(r.get("period_start"), str):
                r["period_start"] = date.fromisoformat(r["period_start"][:10])
            rows.append(r)
        return ExecResult(d["query_id"], d["snapshot_id"], d["columns"], rows, d["sql_hash"], d["notes"],
                          d["replayed"], d["cached"])

    def whoami(self, token: str) -> Principal:
        return principal_from_whoami(self._call("GET", "/v1/whoami", token))

    def snapshots(self) -> SnapshotMeta:
        d = self._call("GET", "/v1/snapshots")
        return SnapshotMeta(d["latest"], date.fromisoformat(d["watermark"]))

    def snapshot_published(self, snapshot_id: str) -> bool:
        return self._call("GET", f"/v1/snapshots/{snapshot_id}")["published"]

    def snapshot_watermark(self, snapshot_id: str) -> date | None:
        wm = self._call("GET", f"/v1/snapshots/{snapshot_id}")["watermark"]
        return date.fromisoformat(wm) if wm else None

    def certified(self, token, req, logical_id, run_id) -> ExecResult:
        return self._result(self._call("POST", "/v1/execute/certified", token, {
            "request": req.model_dump(mode="json"), "logical_id": logical_id, "run_id": run_id}))

    def sql(self, token, sql, params, snapshot_id, logical_id, run_id) -> ExecResult:
        return self._result(self._call("POST", "/v1/execute/sql", token, {
            "sql": sql, "params": {k: (v.isoformat() if isinstance(v, date) else v) for k, v in params.items()},
            "snapshot_id": snapshot_id, "logical_id": logical_id, "run_id": run_id}))

    def cancel(self, token: str, run_id: str) -> bool:
        try:
            return self._call("POST", "/v1/cancel", token, {"run_id": run_id})["cancelled"]
        except Exception:
            return False
