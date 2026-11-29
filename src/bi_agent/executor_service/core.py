"""The SQL executor's authoritative enforcement (the one real trust boundary).

Everything that decides what data leaves the warehouse happens here, in its own
service, regardless of what the agent did before:

1. verify the delegated user token (signature, issuer, audience=executor, expiry, run binding,
   bounded reuse);
2. resolve permissions from the executor's own entitlement directory (token subject only);
3. authorize the analytical request (metric roles, state/product scope, fraud case scope);
4. compile certified requests itself, or re-validate exploratory SQL (authoritative gateway);
5. differencing check + history reservation ATOMICALLY per principal;
6. execute through row-level-security views under the user's scope, idempotently;
7. apply disclosure control before any row is returned;
8. record its own tamper-evident audit trail.

A compromised agent can therefore at most act as users whose valid, run-bound,
short-lived executor tokens it holds, and only through validated read-only queries.
"""

from __future__ import annotations

import re
import threading
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date

import duckdb

from bi_agent.audit import AuditLedger
from bi_agent.cache import ResultCache, cache_key
from bi_agent.contracts import AnalyticalRequest, Filter, FilterOp, ProposalRejected, Route
from bi_agent.executor import Executor, QueryCancelled, QueryTimeout
from bi_agent.executor_service.directory import EntitlementDirectory, NotEntitled
from bi_agent.identity.tokens import Claims, InvalidToken, TokenVerifier
from bi_agent.privacy.disclosure import apply_min_group, differencing_check
from bi_agent.security.authz import Principal, Unauthorized, authorize
from bi_agent.semantic.compiler import compile_request, snapshot_schema
from bi_agent.sqlsafety.validator import validate

ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
MAX_USES_PER_TOKEN = 12  # one run: base query + diagnostic budget + probes
RESTRICTED_TABLE_ROLES = {"fact_fraud_alerts": {"fraud_analyst", "risk_manager", "cfo"}}


class ExecutorError(Exception):
    status = 400


class Forbidden(ExecutorError):
    status = 403


class Unauthenticated(ExecutorError):
    status = 401


class BadRequest(ExecutorError):
    status = 400


class Gone(ExecutorError):
    status = 409


@dataclass
class ExecResult:
    query_id: str
    snapshot_id: str
    columns: list[str]
    rows: list[dict]
    sql_hash: str
    notes: list[str] = field(default_factory=list)
    replayed: bool = False
    cached: bool = False


class ExecutorCore:
    def __init__(self, con: duckdb.DuckDBPyConnection, verifier: TokenVerifier,
                 directory: EntitlementDirectory | None = None):
        self.db = Executor(con)
        self.verifier = verifier
        self.directory = directory or EntitlementDirectory()
        self.audit = AuditLedger()
        self.cache = ResultCache()
        self.history: dict[str, list[AnalyticalRequest]] = defaultdict(list)
        self._principal_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
        self._uses: dict[str, int] = defaultdict(int)
        self._uses_lock = threading.Lock()

    # ---------------------------------------------------------------- identity
    def authenticate(self, token: str, run_id: str | None) -> tuple[Claims, Principal]:
        try:
            claims = self.verifier.verify(token, run_id=run_id)
        except InvalidToken as e:
            self.audit.record("auth.rejected", "unknown", reason=str(e))
            raise Unauthenticated(str(e)) from None
        if run_id is not None:
            with self._uses_lock:
                self._uses[claims.jti] += 1
                if self._uses[claims.jti] > MAX_USES_PER_TOKEN:
                    raise Unauthenticated("token use limit exceeded")
        try:
            principal = self.directory.resolve(claims.sub)
        except NotEntitled as e:
            self.audit.record("auth.rejected", f"awsidc:{claims.sub}", reason=str(e))
            raise Forbidden(str(e)) from None
        return claims, principal

    def whoami(self, token: str) -> dict:
        claims, p = self.authenticate(token, run_id=None)
        return {"sub": claims.sub, "principal_ref": p.principal_ref, "roles": sorted(p.roles),
                "allowed_states": sorted(p.allowed_states) if p.allowed_states is not None else None,
                "allowed_products": sorted(p.allowed_products) if p.allowed_products is not None else None,
                "fraud_cases": sorted(p.fraud_cases), "permission_version": p.permission_version,
                "approver": p.approver}

    # ---------------------------------------------------------------- metadata
    def snapshots(self) -> dict:
        latest = self.db.latest_snapshot()
        return {"latest": latest, "watermark": str(self.db.snapshot_watermark(latest))}

    def snapshot_info(self, snapshot_id: str) -> dict:
        wm = self.db.snapshot_watermark(snapshot_id)
        return {"snapshot_id": snapshot_id, "published": self.db.snapshot_exists(snapshot_id),
                "watermark": str(wm) if wm else None}

    # ---------------------------------------------------------------- certified
    def execute_certified(self, token: str, req: AnalyticalRequest, logical_id: str, run_id: str) -> ExecResult:
        _, p = self.authenticate(token, run_id)
        try:
            authorize(p, req)
        except Unauthorized as e:
            self.audit.record("access.denied", p.principal_ref, run_id=run_id, reason=str(e))
            raise Forbidden(str(e)) from None
        if not self.db.snapshot_exists(req.snapshot_id):
            raise Gone(f"snapshot {req.snapshot_id} is not published")
        try:
            compiled = compile_request(req)
        except ProposalRejected as e:
            raise BadRequest(str(e)) from None
        check = validate(compiled.sql, snapshot_schema(req.snapshot_id))
        if not check.ok:  # certified compiler defect: escalate, never run
            self.audit.record("compiler.defect", p.principal_ref, findings=check.feedback())
            raise BadRequest("certified compiler produced invalid SQL (escalated)")

        exempt = req.case_id is not None and req.case_id in p.fraud_cases
        with self._principal_locks[p.principal_ref]:  # atomic: check + reserve + run + release decision
            if not exempt:
                problem = differencing_check(req, self.history[p.principal_ref],
                                             lambda r, d, v: self._population(p, r, d, v))
                if problem:
                    self.audit.record("disclosure.refused", p.principal_ref, run_id=run_id, reason=problem)
                    raise Forbidden(problem)
            self.history[p.principal_ref].append(req)  # reservation; removed if execution fails
            try:
                key = cache_key(p, req, compiled.sql)
                hit = self.cache.get(key)
                if hit is not None:
                    res = hit
                    cached = True
                else:
                    res = self.db.run(p, compiled.sql, compiled.params, req.snapshot_id,
                                      logical_id=f"{run_id}:{logical_id}", run_id=run_id)
                    cached = False
            except (QueryCancelled, QueryTimeout, ProposalRejected):
                self.history[p.principal_ref].remove(req)
                raise
            out = apply_min_group(res.rows, compiled.disclosure_column, exempt=exempt)
            if not cached:
                self.cache.put(key, res)
        self.audit.record("query.executed", p.principal_ref, run_id=run_id, query_id=res.query_id,
                          request_id=req.request_id, metric_id=req.metric_id, snapshot_id=req.snapshot_id,
                          sql_hash=res.sql_hash, suppressed=out.suppressed, cached=cached,
                          filters=[f.model_dump(mode="json") for f in req.filters])
        cols = [c for c in res.columns if c != compiled.disclosure_column]
        return ExecResult(res.query_id, req.snapshot_id, cols, out.rows, res.sql_hash, out.notes,
                          replayed=res.replayed, cached=cached)

    def _population(self, p: Principal, req: AnalyticalRequest, dim: str, values: set[str]) -> int:
        probe = AnalyticalRequest.model_validate(req.model_copy(update={
            "request_id": "probe", "dimensions": (), "comparison": None, "ranking": None, "route": Route.CERTIFIED,
            "filters": tuple(f for f in req.filters if f.dimension != dim)
            + (Filter(dimension=dim, op=FilterOp.IN, values=tuple(sorted(values))),),
        }).model_dump())
        c = compile_request(probe)
        r = self.db.run(p, c.sql, c.params, probe.snapshot_id, logical_id=f"probe:{uuid.uuid4().hex}")
        return min((row.get("_population") or 0) for row in r.rows) if r.rows else 0

    # ---------------------------------------------------------------- exploratory
    def execute_sql(self, token: str, sql: str, params: dict, snapshot_id: str, logical_id: str,
                    run_id: str) -> ExecResult:
        _, p = self.authenticate(token, run_id)
        if not self.db.snapshot_exists(snapshot_id):
            raise Gone(f"snapshot {snapshot_id} is not published")
        params = {k: (date.fromisoformat(v) if isinstance(v, str) and ISO_DATE.fullmatch(v) else v)
                  for k, v in params.items()}
        check = validate(sql, snapshot_schema(snapshot_id))  # authoritative; the agent's check is advisory
        if not check.ok:
            self.audit.record("sql.rejected", p.principal_ref, run_id=run_id, findings=check.feedback(),
                              forbidden=check.forbidden)
            raise (Forbidden if check.forbidden else BadRequest)("SQL rejected: " + check.feedback())
        for table, roles in RESTRICTED_TABLE_ROLES.items():
            if table in sql and not (p.roles & roles):
                raise Forbidden(f"{table} requires an authorized role")
        with self._principal_locks[p.principal_ref]:
            res = self.db.run(p, sql, params, snapshot_id, logical_id=f"{run_id}:{logical_id}", run_id=run_id)
            out = apply_min_group(res.rows, "_population" if "_population" in res.columns else None)
        self.audit.record("query.executed", p.principal_ref, run_id=run_id, query_id=res.query_id,
                          route="exploratory", sql_hash=res.sql_hash, snapshot_id=snapshot_id)
        cols = [c for c in res.columns if c != "_population"]
        return ExecResult(res.query_id, snapshot_id, cols, out.rows, res.sql_hash, out.notes, replayed=res.replayed)

    def cancel(self, token: str, run_id: str) -> bool:
        self.authenticate(token, run_id)
        return self.db.cancel(run_id)

