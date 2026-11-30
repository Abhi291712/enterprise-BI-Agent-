"""Identity-scoped, idempotent query execution (v1.2 §07-08).

Local stand-in for the trusted Redshift Data API executor:
- each execution gets its own connection with per-principal row-level-security views
  (Redshift: RLS policies evaluated against the propagated Identity Center user);
- every logical query has a stable idempotency key (Data API `ClientToken`) recorded in
  a durable ledger, so a crash-and-resume never submits the same expensive query twice;
- statement timeout, output row cap and explicit cancellation are enforced.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal

import duckdb
import sqlglot

from bi_agent.contracts import ProposalRejected
from bi_agent.security.authz import Principal
from bi_agent.semantic.compiler import snapshot_schema
from bi_agent.semantic.registry import DIM_COLUMNS, FACT_COLUMNS
from bi_agent.sqlsafety.validator import rewrite_to_rls_views, validate

ROW_CAP = 5_000
HEARTBEAT_S = 10
CASE_ID = re.compile(r"CASE-\d{1,10}")
TIMEOUT_S = 25.0


@dataclass
class QueryResult:
    query_id: str
    snapshot_id: str
    columns: list[str]
    rows: list[dict]
    sql_hash: str
    elapsed_ms: int
    truncated: bool = False
    replayed: bool = False


@dataclass
class ExecutionLedger:
    """Durable ledger keyed by idempotency key. In AWS: an Aurora table storing statement IDs."""

    entries: dict[str, QueryResult] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    # In-process ledger (single process only). The executor service uses the shared
    # transactional `StoreLedger` instead, so replays hold across replicas and restarts.
    def begin(self, key: str):
        with self._lock:
            hit = self.entries.get(key)
        return (hit, None) if hit is not None else (None, key)

    def heartbeat(self, claim) -> None:
        return None

    def set_statement(self, claim, statement_id: str) -> None:
        return None

    def complete(self, claim, result: QueryResult) -> None:
        with self._lock:
            self.entries[claim] = result

    def abort(self, claim) -> None:
        return None


class QueryCancelled(RuntimeError):
    pass


class QueryTimeout(RuntimeError):
    pass


def idempotency_key(principal: Principal, sql: str, params: dict, snapshot_id: str, logical_id: str) -> str:
    payload = json.dumps([principal.principal_ref, principal.permission_version, sql, params, snapshot_id,
                          logical_id], sort_keys=True, default=str)
    return hashlib.sha256(payload.encode()).hexdigest()


class Executor:
    def __init__(self, con: duckdb.DuckDBPyConnection, region_ids: dict[str, int] | None = None):
        self.con = con
        self.ledger = ExecutionLedger()
        self._cancel: dict[str, duckdb.DuckDBPyConnection] = {}
        self.region_ids = region_ids or {
            code: rid for rid, code in self._q(
                f"SELECT region_id, state_code FROM {snapshot_schema(self.latest_snapshot())}.dim_region")
        }
        self.product_ids = {
            name: pid for pid, name in self._q(
                f"SELECT product_id, product_name FROM {snapshot_schema(self.latest_snapshot())}.dim_product")
        }

    def _q(self, sql: str, params: list | None = None) -> list[tuple]:
        """Metadata reads on a per-call cursor: a DuckDB connection refuses concurrent calls."""
        cur = self.con.cursor()
        try:
            return cur.execute(sql, params or []).fetchall()
        finally:
            cur.close()

    def latest_snapshot(self) -> str:
        rows = self._q(
            "SELECT snapshot_id FROM meta.snapshots WHERE published AND reconciled ORDER BY watermark DESC LIMIT 1")
        if not rows:
            raise RuntimeError("no published snapshot")
        return rows[0][0]

    def snapshot_exists(self, snapshot_id: str) -> bool:
        return bool(self._q("SELECT 1 FROM meta.snapshots WHERE snapshot_id = ? AND published", [snapshot_id]))

    def snapshot_watermark(self, snapshot_id: str):
        rows = self._q("SELECT watermark FROM meta.snapshots WHERE snapshot_id = ?", [snapshot_id])
        return rows[0][0] if rows else None

    # -- RLS -----------------------------------------------------------------------------
    def _scoped_connection(self, principal: Principal, snapshot_id: str,
                           case_id: str | None = None) -> duckdb.DuckDBPyConnection:
        cur = self.con.cursor()
        schema = snapshot_schema(snapshot_id)
        preds: list[str] = []
        state_pred = ""
        if principal.allowed_states is not None:
            ids = sorted(self.region_ids[s] for s in principal.allowed_states if s in self.region_ids) or [-1]
            state_pred = f"region_id IN ({', '.join(map(str, ids))})"
            preds.append(state_pred)
        if principal.allowed_products is not None:
            ids = sorted(self.product_ids[p] for p in principal.allowed_products if p in self.product_ids) or [-1]
            preds.append(f"product_id IN ({', '.join(map(str, ids))})")
        where = (" WHERE " + " AND ".join(preds)) if preds else ""
        for t in FACT_COLUMNS:
            if t == "fact_fraud_case_alerts":
                # Case-level isolation in the data layer: only the ONE requested case, and only if assigned.
                case_pred = (f"case_id = '{case_id}'" if case_id and case_id in principal.fraud_cases
                             and CASE_ID.fullmatch(case_id) else "1 = 0")
                cur.execute(f"CREATE TEMP VIEW rls_{t} AS SELECT * FROM {schema}.{t} WHERE "
                            + " AND ".join(preds + [case_pred]))
                continue
            cur.execute(f"CREATE TEMP VIEW rls_{t} AS SELECT * FROM {schema}.{t}{where}")
        for t in DIM_COLUMNS:
            dim_where = f" WHERE {state_pred}" if t == "dim_region" and state_pred else ""
            cur.execute(f"CREATE TEMP VIEW rls_{t} AS SELECT * FROM {schema}.{t}{dim_where}")
        return cur

    # -- execution -------------------------------------------------------------------------
    def run(self, principal: Principal, sql: str, params: dict, snapshot_id: str, logical_id: str,
            run_id: str | None = None, case_id: str | None = None, idempotent: bool = True,
            trusted: bool = False, before_statement: Callable[[], float] | None = None,
            should_cancel: Callable[[], bool] | None = None) -> QueryResult:
        """Run one statement under the principal's RLS views.

        trusted=True is ONLY for SQL the executor itself generated (privacy probes): it skips the
        model-facing validator (which forbids UNION) but still runs through the RLS rewrite.
        before_statement charges the physical statement budget and returns the seconds left before
        the run's shared deadline. should_cancel is polled while the statement runs (cross-replica).
        """
        if not self.snapshot_exists(snapshot_id):
            raise ProposalRejected(f"snapshot {snapshot_id} is not published")
        schema = snapshot_schema(snapshot_id)
        if trusted:
            tree = sqlglot.parse_one(sql, read="duckdb")
        else:
            check = validate(sql, schema)
            if not check.ok:
                raise ProposalRejected("SQL failed validation: " + check.feedback())
            tree = check.tree

        key = idempotency_key(principal, sql, params, snapshot_id, f"{logical_id}|{case_id}")
        cached, claim = self.ledger.begin(key) if idempotent else (None, None)
        if cached is not None:
            return QueryResult(**{**cached.__dict__, "replayed": True})
        if claim is not None and getattr(claim, "previous_statement", None):
            self.reconcile(claim.previous_statement)
        if should_cancel and should_cancel():
            if claim is not None:
                self.ledger.abort(claim)
            raise QueryCancelled("query cancelled")
        timeout = TIMEOUT_S
        try:
            if before_statement:
                timeout = max(0.0, min(TIMEOUT_S, before_statement()))
            result = self._execute(principal, tree, schema, sql, params, snapshot_id, run_id, case_id,
                                   timeout, should_cancel, claim)
        except BaseException:
            if claim is not None:
                self.ledger.abort(claim)
            raise
        if claim is not None:
            self.ledger.complete(claim, result)  # raises LeaseLost if another replica took over
        return result

    def reconcile(self, statement_id: str) -> str:
        """A crashed owner left a statement behind. Local DuckDB statements die with their process.
        Against Redshift this calls DescribeStatement and CancelStatement before re-running."""
        return "abandoned"

    def _execute(self, principal, tree, schema, sql, params, snapshot_id, run_id, case_id,
                 timeout, should_cancel, claim) -> QueryResult:
        rewritten = rewrite_to_rls_views(tree, schema)
        cur = self._scoped_connection(principal, snapshot_id, case_id)
        query_id = f"q_{uuid.uuid4().hex[:12]}"
        if claim is not None:
            self.ledger.set_statement(claim, query_id)
        if run_id:
            self._cancel[run_id] = cur
        state = {"why": None}
        done = threading.Event()

        def watch() -> None:  # deadline, cross-replica cancel, and lease heartbeat for this statement
            deadline = time.monotonic() + timeout
            beat = time.monotonic()
            while not done.wait(0.2):
                try:
                    if time.monotonic() >= deadline:
                        state["why"] = "timeout"
                    elif should_cancel and should_cancel():
                        state["why"] = "cancelled"
                    elif claim is not None and time.monotonic() - beat > HEARTBEAT_S:
                        self.ledger.heartbeat(claim)
                        beat = time.monotonic()
                except Exception:  # lease lost or store unreachable: stop rather than run unowned
                    state["why"] = "lease"
                if state["why"]:
                    cur.interrupt()
                    return

        watcher = threading.Thread(target=watch, daemon=True)
        watcher.start()
        t0 = time.perf_counter()
        try:
            rel = cur.execute(rewritten, params)
            cols = [d[0] for d in rel.description]
            raw = rel.fetchmany(ROW_CAP + 1)
        except duckdb.InterruptException as e:
            why = state["why"] or ("cancelled" if run_id and run_id not in self._cancel else "timeout")
            if why == "cancelled":
                raise QueryCancelled("query cancelled") from e
            if why == "lease":
                raise QueryCancelled("execution lease lost; stopped") from e
            raise QueryTimeout(f"query exceeded {timeout:.0f}s") from e
        finally:
            done.set()
            watcher.join(1)
            if run_id:
                self._cancel.pop(run_id, None)
            cur.close()
        truncated = len(raw) > ROW_CAP
        rows = [dict(zip(cols, (_plain(v) for v in r), strict=True)) for r in raw[:ROW_CAP]]
        return QueryResult(
            query_id=query_id, snapshot_id=snapshot_id, columns=cols, rows=rows,
            sql_hash=hashlib.sha256(sql.encode()).hexdigest()[:16],
            elapsed_ms=int((time.perf_counter() - t0) * 1000), truncated=truncated,
        )

    def cancel(self, run_id: str) -> bool:
        cur = self._cancel.pop(run_id, None)
        if cur is None:
            return False
        cur.interrupt()
        return True


def _plain(v: object) -> object:
    if isinstance(v, Decimal):
        return v  # keep fixed-point; never float for money
    if hasattr(v, "date") and hasattr(v, "hour"):
        return v.date()
    return v
