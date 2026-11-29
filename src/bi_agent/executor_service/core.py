"""The SQL executor's authoritative enforcement (the one real trust boundary).

Everything that decides what data leaves the warehouse happens here, in its own
service, regardless of what the agent did before:

1. verify the delegated user token (signature, issuer, audience=executor, expiry, run binding,
   bounded reuse);
2. resolve permissions from the executor's own entitlement directory (token subject only);
3. authorize the analytical request (metric roles, state/product scope, fraud case scope);
4. compile certified requests itself, or re-validate exploratory SQL (authoritative gateway);
5. differencing check + history reservation ATOMICALLY per principal, in the SHARED
   transactional store (holds across replicas and restarts - v1.2.2);
6. execute through row-level-security views under the user's scope, idempotently;
7. apply disclosure control before any row is returned;
8. record its own tamper-evident audit trail.

A compromised agent can therefore at most act as users whose valid, run-bound,
short-lived executor tokens it holds, and only through validated read-only queries.
"""

from __future__ import annotations

import os
import re
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import date

import duckdb

from bi_agent.audit import AuditLedger
from bi_agent.cache import ResultCache, cache_key
from bi_agent.contracts import AnalyticalRequest, Filter, FilterOp, ProposalRejected, Route
from bi_agent.executor import Executor
from bi_agent.executor_service.directory import EntitlementDirectory, NotEntitled
from bi_agent.executor_service.store import InProgress, Refused, SecurityStore, SqliteStore, StoreLedger
from bi_agent.identity.tokens import Claims, InvalidToken, TokenVerifier
from bi_agent.privacy.disclosure import apply_min_group, differencing_check
from bi_agent.privacy.exploratory import UnsafeQuery, analyze
from bi_agent.security.authz import Principal, Unauthorized, authorize
from bi_agent.semantic.compiler import compile_request, snapshot_schema
from bi_agent.semantic.registry import METRICS
from bi_agent.sqlsafety.validator import validate

ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
MAX_USES_PER_TOKEN = 12  # one run-bound token: base query + diagnostic budget + metadata calls
# Execution budgets, independent of token limits and of the LLM token budget (v1.2.2).
RUN_QUERY_BUDGET = int(os.environ.get("BI_AGENT_RUN_QUERY_BUDGET", "10"))
PRINCIPAL_HOURLY_BUDGET = int(os.environ.get("BI_AGENT_PRINCIPAL_HOURLY_BUDGET", "120"))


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


class Busy(ExecutorError):
    status = 409


class TooMany(ExecutorError):
    status = 429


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
                 directory: EntitlementDirectory | None = None, store: SecurityStore | None = None):
        self.db = Executor(con)
        self.verifier = verifier
        self.directory = directory or EntitlementDirectory()
        self.audit = AuditLedger()
        self.cache = ResultCache()
        # Shared transactional security state. Default: a private SQLite file (single-host dev).
        self.store = store or SqliteStore(os.path.join(tempfile.mkdtemp(prefix="bi-sec-"), "security.db"))
        self.db.ledger = StoreLedger(self.store)

    # ---------------------------------------------------------------- identity
    def authenticate(self, token: str, run_id: str | None) -> tuple[Claims, Principal]:
        try:
            claims = self.verifier.verify(token, run_id=run_id)
        except InvalidToken as e:
            self.audit.record("auth.rejected", "unknown", reason=str(e))
            raise Unauthenticated(str(e)) from None
        if run_id is not None:
            try:
                self.store.use_token(claims.jti, MAX_USES_PER_TOKEN, float(claims.exp))
            except Refused as e:
                raise Unauthenticated(str(e)) from None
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

    def _budget(self, p: Principal, run_id: str) -> None:
        try:
            self.store.consume_budget(run_id, p.principal_ref, RUN_QUERY_BUDGET, PRINCIPAL_HOURLY_BUDGET)
        except Refused as e:
            self.audit.record("budget.refused", p.principal_ref, run_id=run_id, reason=str(e))
            raise TooMany(str(e)) from None

    # ---------------------------------------------------------------- metadata
    def snapshots(self) -> dict:
        latest = self.db.latest_snapshot()
        return {"latest": latest, "watermark": str(self.db.snapshot_watermark(latest))}

    def snapshot_info(self, snapshot_id: str) -> dict:
        wm = self.db.snapshot_watermark(snapshot_id)
        return {"snapshot_id": snapshot_id, "published": self.db.snapshot_exists(snapshot_id),
                "watermark": str(wm) if wm else None}

    # ---------------------------------------------------------------- privacy reservation
    def _reserve(self, p: Principal, req: AnalyticalRequest, run_id: str) -> str:
        """Differencing check + reservation, atomic per principal across all replicas."""
        def check(history: list[dict]) -> str | None:
            prior = [AnalyticalRequest.model_validate(h) for h in history]
            try:
                return differencing_check(req, prior, lambda r, d, v: self._population(p, r, d, v),
                                          lambda r: self._period_population(p, r))
            except ProposalRejected:
                return "disclosure safety of this query could not be established"
        try:
            return self.store.reserve(p.principal_ref, req.model_dump(mode="json"), check)
        except Refused as e:
            self.audit.record("disclosure.refused", p.principal_ref, run_id=run_id, reason=str(e))
            raise Forbidden(str(e)) from None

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
        self._budget(p, run_id)

        # Only a case-scoped metric is exempt from aggregate disclosure rules, and only because
        # its data is confined by the case RLS view to ONE case assigned to this investigator.
        case_scoped = METRICS[req.metric_id].requires_case
        rid = None if case_scoped else self._reserve(p, req, run_id)
        try:
            key = cache_key(p, req, compiled.sql)
            hit = self.cache.get(key)
            if hit is not None:
                res, cached = hit, True
            else:
                res = self.db.run(p, compiled.sql, compiled.params, req.snapshot_id,
                                  logical_id=f"{run_id}:{logical_id}", run_id=run_id, case_id=req.case_id)
                cached = False
        except InProgress as e:
            if rid:
                self.store.release_reservation(rid)
            raise Busy(str(e)) from None
        except BaseException:
            if rid:
                self.store.release_reservation(rid)  # nothing disclosed: withdraw the reservation
            raise
        out = apply_min_group(res.rows, compiled.disclosure_column, exempt=case_scoped)
        if rid:
            self.store.commit_reservation(rid)
        if not cached:
            self.cache.put(key, res)
        self.audit.record("query.executed", p.principal_ref, run_id=run_id, query_id=res.query_id,
                          request_id=req.request_id, metric_id=req.metric_id, snapshot_id=req.snapshot_id,
                          sql_hash=res.sql_hash, suppressed=out.suppressed, cached=cached, case_id=req.case_id,
                          filters=[f.model_dump(mode="json") for f in req.filters])
        cols = [c for c in res.columns if c != compiled.disclosure_column]
        return ExecResult(res.query_id, req.snapshot_id, cols, out.rows, res.sql_hash, out.notes,
                          replayed=res.replayed, cached=cached)

    def _probe(self, p: Principal, probe: AnalyticalRequest) -> int:
        c = compile_request(probe)
        r = self.db.run(p, c.sql, c.params, probe.snapshot_id, logical_id="probe", idempotent=False)
        return min((row.get("_population") or 0) for row in r.rows) if r.rows else 0

    def _population(self, p: Principal, req: AnalyticalRequest, dim: str, values: set[str]) -> int:
        probe = AnalyticalRequest.model_validate(req.model_copy(update={
            "request_id": "probe", "dimensions": (), "comparison": None, "ranking": None, "route": Route.CERTIFIED,
            "filters": tuple(f for f in req.filters if f.dimension != dim)
            + (Filter(dimension=dim, op=FilterOp.IN, values=tuple(sorted(values))),),
        }).model_dump())
        return self._probe(p, probe)

    def _period_population(self, p: Principal, req: AnalyticalRequest) -> int:
        """Smallest group population in a date range, at the request's own grouping."""
        probe = AnalyticalRequest.model_validate(req.model_copy(update={
            "request_id": "probe", "comparison": None, "ranking": None, "route": Route.CERTIFIED,
        }).model_dump())
        return self._probe(p, probe)

    # ---------------------------------------------------------------- exploratory
    def execute_sql(self, token: str, sql: str, params: dict, snapshot_id: str, logical_id: str,
                    run_id: str) -> ExecResult:
        _, p = self.authenticate(token, run_id)
        if not self.db.snapshot_exists(snapshot_id):
            raise Gone(f"snapshot {snapshot_id} is not published")
        params = {k: (date.fromisoformat(v) if isinstance(v, str) and ISO_DATE.fullmatch(v) else v)
                  for k, v in params.items()}
        schema = snapshot_schema(snapshot_id)
        check = validate(sql, schema)  # authoritative; the agent's check is advisory
        if not check.ok:
            self.audit.record("sql.rejected", p.principal_ref, run_id=run_id, findings=check.feedback(),
                              forbidden=check.forbidden)
            raise (Forbidden if check.forbidden else BadRequest)("SQL rejected: " + check.feedback())
        # Disclosure: never trust the model. Establish a safe shape or refuse.
        try:
            shape = analyze(check.tree, schema, params, snapshot_id, f"x_{uuid.uuid4().hex[:10]}")
        except UnsafeQuery as e:
            self.audit.record("disclosure.refused", p.principal_ref, run_id=run_id, route="exploratory",
                              reason=str(e))
            raise Forbidden(f"exploratory query refused: {e}") from None
        try:
            authorize(p, shape.request)  # metric roles + state/product scope, same as certified
        except Unauthorized as e:
            self.audit.record("access.denied", p.principal_ref, run_id=run_id, reason=str(e))
            raise Forbidden(str(e)) from None
        self._budget(p, run_id)
        rid = self._reserve(p, shape.request, run_id)
        try:
            res = self.db.run(p, sql, params, snapshot_id, logical_id=f"{run_id}:{logical_id}", run_id=run_id)
            pop = self.db.run(p, shape.population_sql, {k: v for k, v in params.items()
                                                       if f"${k}" in shape.population_sql},
                              snapshot_id, logical_id=f"{run_id}:{logical_id}:population", run_id=run_id)
        except InProgress as e:
            self.store.release_reservation(rid)
            raise Busy(str(e)) from None
        except BaseException:
            self.store.release_reservation(rid)
            raise
        sizes = {tuple(r[a] for a in shape.group_aliases): r["_population"] for r in pop.rows}
        rows = [{**r, "_population": sizes.get(tuple(r.get(a) for a in shape.group_aliases), 0)} for r in res.rows]
        out = apply_min_group(rows, "_population", value_columns=shape.value_columns)
        self.store.commit_reservation(rid)
        self.audit.record("query.executed", p.principal_ref, run_id=run_id, query_id=res.query_id,
                          route="exploratory", sql_hash=res.sql_hash, snapshot_id=snapshot_id,
                          suppressed=out.suppressed, metric_id=shape.request.metric_id,
                          filters=[f.model_dump(mode="json") for f in shape.request.filters])
        return ExecResult(res.query_id, snapshot_id, list(res.columns), out.rows, res.sql_hash, out.notes,
                          replayed=res.replayed)

    def cancel(self, token: str, run_id: str) -> bool:
        self.authenticate(token, run_id)
        return self.db.cancel(run_id)
