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
from dataclasses import dataclass, field
from decimal import Decimal

import duckdb

from bi_agent.contracts import ProposalRejected
from bi_agent.security.authz import Principal
from bi_agent.semantic.compiler import snapshot_schema
from bi_agent.semantic.registry import DIM_COLUMNS, FACT_COLUMNS
from bi_agent.sqlsafety.validator import rewrite_to_rls_views, validate

ROW_CAP = 5_000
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
    def begin(self, key: str) -> QueryResult | None:
        with self._lock:
            return self.entries.get(key)

    def complete(self, key: str, result: QueryResult) -> None:
        with self._lock:
            self.entries[key] = result

    def abort(self, key: str) -> None:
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
            run_id: str | None = None, case_id: str | None = None, idempotent: bool = True) -> QueryResult:
        if not self.snapshot_exists(snapshot_id):
            raise ProposalRejected(f"snapshot {snapshot_id} is not published")
        schema = snapshot_schema(snapshot_id)
        check = validate(sql, schema)
        if not check.ok:
            raise ProposalRejected("SQL failed validation: " + check.feedback())

        key = idempotency_key(principal, sql, params, snapshot_id, f"{logical_id}|{case_id}")
        cached = self.ledger.begin(key) if idempotent else None
        if cached is not None:
            return QueryResult(**{**cached.__dict__, "replayed": True})
        try:
            result = self._execute(principal, check, schema, sql, params, snapshot_id, run_id, case_id)
        except BaseException:
            if idempotent:
                self.ledger.abort(key)
            raise
        if idempotent:
            self.ledger.complete(key, result)
        return result

    def _execute(self, principal, check, schema, sql, params, snapshot_id, run_id, case_id) -> QueryResult:

        rewritten = rewrite_to_rls_views(check.tree, schema)
        cur = self._scoped_connection(principal, snapshot_id, case_id)
        if run_id:
            self._cancel[run_id] = cur
        timer = threading.Timer(TIMEOUT_S, cur.interrupt)
        timer.start()
        t0 = time.perf_counter()
        try:
            rel = cur.execute(rewritten, params)
            cols = [d[0] for d in rel.description]
            raw = rel.fetchmany(ROW_CAP + 1)
        except duckdb.InterruptException as e:
            if run_id and run_id not in self._cancel:
                raise QueryCancelled("query cancelled") from e
            raise QueryTimeout(f"query exceeded {TIMEOUT_S}s") from e
        finally:
            timer.cancel()
            if run_id:
                self._cancel.pop(run_id, None)
            cur.close()
        truncated = len(raw) > ROW_CAP
        rows = [dict(zip(cols, (_plain(v) for v in r), strict=True)) for r in raw[:ROW_CAP]]
        result = QueryResult(
            query_id=f"q_{uuid.uuid4().hex[:12]}", snapshot_id=snapshot_id, columns=cols, rows=rows,
            sql_hash=hashlib.sha256(sql.encode()).hexdigest()[:16],
            elapsed_ms=int((time.perf_counter() - t0) * 1000), truncated=truncated,
        )
        return result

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
