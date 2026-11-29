"""Shared transactional security state for the executor (v1.2.2).

Everything that must hold ACROSS executor replicas and restarts lives here, not in
process memory:

- privacy history + disclosure RESERVATIONS (differencing checks are atomic per principal)
- the execution idempotency ledger (a logical query runs once; replays return the stored result)
- token use counters (bounded reuse of a run-bound token)
- per-run and per-principal execution budgets

Backends:
- `PostgresStore` — production (Aurora PostgreSQL). Per-principal `pg_advisory_xact_lock`,
  `INSERT ... ON CONFLICT` upserts, one transaction per decision.
- `SqliteStore` — local development and multi-process tests on one host. `BEGIN IMMEDIATE`
  takes the database write lock, so decisions are serialized across processes.

Both expose the same API and pass the same test suite (Postgres in CI).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS privacy_history (
        id TEXT PRIMARY KEY, principal TEXT NOT NULL, request_json TEXT NOT NULL,
        status TEXT NOT NULL, created_at DOUBLE PRECISION NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS privacy_history_principal ON privacy_history (principal)",
    """CREATE TABLE IF NOT EXISTS exec_ledger (
        idem_key TEXT PRIMARY KEY, status TEXT NOT NULL, payload TEXT, updated_at DOUBLE PRECISION NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS token_uses (
        jti TEXT PRIMARY KEY, uses INTEGER NOT NULL, expires_at DOUBLE PRECISION NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS run_budget (
        run_id TEXT PRIMARY KEY, principal TEXT NOT NULL, queries INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS principal_budget (
        principal TEXT NOT NULL, window_start BIGINT NOT NULL, queries INTEGER NOT NULL,
        PRIMARY KEY (principal, window_start))""",
]

RUNNING_STALE_S = 120  # a 'running' ledger entry older than this is treated as crashed and can be retaken


class Refused(PermissionError):
    """A security decision said no (differencing, budget, token reuse)."""


class InProgress(RuntimeError):
    """The same logical query is executing elsewhere; the caller should retry or poll."""


class SecurityStore:
    """Backend-neutral logic; subclasses provide `_txn(lock_key)` and the SQL dialect."""

    placeholder = "?"

    # -- plumbing -------------------------------------------------------------------------
    @contextmanager
    def _txn(self, lock_key: str | None = None) -> Iterator[Any]:  # pragma: no cover - abstract
        raise NotImplementedError
        yield

    def _q(self, sql: str) -> str:
        return sql.replace("?", self.placeholder)

    # -- privacy history -----------------------------------------------------------------
    def reserve(self, principal: str, request: dict, check: Callable[[list[dict]], str | None]) -> str:
        """Atomically: read the principal's history, run the differencing check, record a reservation.

        Concurrent requests for the same principal (on any replica) are serialized, so two
        queries that are each safe alone but unsafe together cannot both be released.
        """
        with self._txn(f"privacy:{principal}") as cur:
            cur.execute(self._q("SELECT request_json FROM privacy_history WHERE principal = ? "
                                "AND status IN ('reserved', 'committed') ORDER BY created_at"), (principal,))
            history = [json.loads(r[0]) for r in cur.fetchall()]
            problem = check(history)
            if problem:
                raise Refused(problem)
            rid = uuid.uuid4().hex
            cur.execute(self._q("INSERT INTO privacy_history (id, principal, request_json, status, created_at) "
                                "VALUES (?, ?, ?, 'reserved', ?)"),
                        (rid, principal, json.dumps(request, default=str), time.time()))
            return rid

    def commit_reservation(self, rid: str) -> None:
        with self._txn() as cur:
            cur.execute(self._q("UPDATE privacy_history SET status = 'committed' WHERE id = ?"), (rid,))

    def release_reservation(self, rid: str) -> None:
        """Execution failed: nothing was disclosed, so the reservation is withdrawn."""
        with self._txn() as cur:
            cur.execute(self._q("DELETE FROM privacy_history WHERE id = ? AND status = 'reserved'"), (rid,))

    def history(self, principal: str) -> list[dict]:
        with self._txn() as cur:
            cur.execute(self._q("SELECT request_json FROM privacy_history WHERE principal = ? "
                                "AND status = 'committed' ORDER BY created_at"), (principal,))
            return [json.loads(r[0]) for r in cur.fetchall()]

    # -- idempotency ledger ----------------------------------------------------------------
    def ledger_begin(self, key: str) -> dict | None:
        """Claim a logical execution. Returns the stored payload for a completed replay, else None."""
        with self._txn(f"ledger:{key}") as cur:
            cur.execute(self._q("SELECT status, payload, updated_at FROM exec_ledger WHERE idem_key = ?"), (key,))
            row = cur.fetchone()
            now = time.time()
            if row is None:
                cur.execute(self._q("INSERT INTO exec_ledger (idem_key, status, payload, updated_at) "
                                    "VALUES (?, 'running', NULL, ?)"), (key, now))
                return None
            status, payload, updated = row
            if status == "done":
                return json.loads(payload)
            if now - float(updated) < RUNNING_STALE_S:
                raise InProgress("this query is already running")
            cur.execute(self._q("UPDATE exec_ledger SET updated_at = ? WHERE idem_key = ?"), (now, key))
            return None

    def ledger_complete(self, key: str, payload: dict) -> None:
        with self._txn() as cur:
            cur.execute(self._q("UPDATE exec_ledger SET status = 'done', payload = ?, updated_at = ? "
                                "WHERE idem_key = ?"), (json.dumps(payload, default=str), time.time(), key))

    def ledger_abort(self, key: str) -> None:
        with self._txn() as cur:
            cur.execute(self._q("DELETE FROM exec_ledger WHERE idem_key = ? AND status = 'running'"), (key,))

    # -- token reuse -------------------------------------------------------------------------
    def use_token(self, jti: str, limit: int, expires_at: float) -> int:
        with self._txn(f"token:{jti}") as cur:
            cur.execute(self._q("SELECT uses FROM token_uses WHERE jti = ?"), (jti,))
            row = cur.fetchone()
            uses = (row[0] if row else 0) + 1
            if uses > limit:
                raise Refused("token use limit exceeded")
            if row:
                cur.execute(self._q("UPDATE token_uses SET uses = ? WHERE jti = ?"), (uses, jti))
            else:
                cur.execute(self._q("INSERT INTO token_uses (jti, uses, expires_at) VALUES (?, ?, ?)"),
                            (jti, uses, expires_at))
            return uses

    # -- budgets -------------------------------------------------------------------------------
    def consume_budget(self, run_id: str, principal: str, run_limit: int, principal_limit: int,
                       window_s: int = 3600) -> None:
        """Per-run and per-principal query budgets, independent of any token's own limit."""
        window = int(time.time() // window_s) * window_s
        with self._txn(f"budget:{principal}") as cur:
            cur.execute(self._q("SELECT queries FROM run_budget WHERE run_id = ?"), (run_id,))
            row = cur.fetchone()
            run_q = (row[0] if row else 0) + 1
            if run_q > run_limit:
                raise Refused(f"run query budget of {run_limit} exhausted")
            cur.execute(self._q("SELECT queries FROM principal_budget WHERE principal = ? AND window_start = ?"),
                        (principal, window))
            prow = cur.fetchone()
            p_q = (prow[0] if prow else 0) + 1
            if p_q > principal_limit:
                raise Refused(f"hourly query budget of {principal_limit} exhausted")
            if row:
                cur.execute(self._q("UPDATE run_budget SET queries = ? WHERE run_id = ?"), (run_q, run_id))
            else:
                cur.execute(self._q("INSERT INTO run_budget (run_id, principal, queries) VALUES (?, ?, ?)"),
                            (run_id, principal, run_q))
            if prow:
                cur.execute(self._q("UPDATE principal_budget SET queries = ? WHERE principal = ? AND window_start = ?"),
                            (p_q, principal, window))
            else:
                cur.execute(self._q("INSERT INTO principal_budget (principal, window_start, queries) VALUES (?, ?, ?)"),
                            (principal, window, p_q))


class SqliteStore(SecurityStore):
    def __init__(self, path: str):
        if path == ":memory:":
            raise ValueError("use a file path: the store must be shared between connections and processes")
        self.path = path
        con = self._connect()
        try:
            con.execute("PRAGMA journal_mode=WAL")
            for stmt in SCHEMA:
                con.execute(stmt.replace("DOUBLE PRECISION", "REAL"))
            con.commit()
        finally:
            con.close()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        con.execute("PRAGMA busy_timeout = 30000")
        return con

    @contextmanager
    def _txn(self, lock_key: str | None = None) -> Iterator[sqlite3.Cursor]:
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")  # database write lock: serializes writers across processes
            cur = con.cursor()
            try:
                yield cur
            except BaseException:
                con.execute("ROLLBACK")
                raise
            con.execute("COMMIT")
        finally:
            con.close()


class PostgresStore(SecurityStore):
    placeholder = "%s"

    def __init__(self, dsn: str):
        import psycopg  # optional dependency: pip install .[postgres]

        self._psycopg = psycopg
        self.dsn = dsn
        with psycopg.connect(dsn, autocommit=True) as con:
            con.execute("SELECT pg_advisory_lock(7177)")  # serialize concurrent schema creation
            try:
                for stmt in SCHEMA:
                    con.execute(stmt)
            finally:
                con.execute("SELECT pg_advisory_unlock(7177)")

    @contextmanager
    def _txn(self, lock_key: str | None = None) -> Iterator[Any]:
        with self._psycopg.connect(self.dsn) as con:  # one transaction; commit on success, rollback on error
            with con.cursor() as cur:
                if lock_key:
                    key = int.from_bytes(hashlib.sha256(lock_key.encode()).digest()[:8], "big", signed=True)
                    cur.execute("SELECT pg_advisory_xact_lock(%s)", (key,))
                yield cur


def open_store(url: str) -> SecurityStore:
    if url.startswith(("postgresql://", "postgres://")):
        return PostgresStore(url)
    if url.startswith("sqlite:///"):
        return SqliteStore(url[len("sqlite:///"):])
    raise ValueError("BI_AGENT_SECURITY_STORE must be postgresql://... or sqlite:///path")


# ---------------------------------------------------------------------------------------------
# Typed (lossless) JSON for stored query results: money stays Decimal, dates stay dates.
def _enc(v: Any) -> Any:
    from datetime import date
    from decimal import Decimal

    if isinstance(v, Decimal):
        return {"$d": str(v)}
    if isinstance(v, date):
        return {"$date": v.isoformat()}
    return v


def _dec(v: Any) -> Any:
    from datetime import date
    from decimal import Decimal

    if isinstance(v, dict) and len(v) == 1:
        if "$d" in v:
            return Decimal(v["$d"])
        if "$date" in v:
            return date.fromisoformat(v["$date"])
    return v


class StoreLedger:
    """Executor idempotency ledger backed by the shared store (Data API ClientToken equivalent)."""

    def __init__(self, store: SecurityStore):
        self.store = store

    def begin(self, key: str):
        from bi_agent.executor import QueryResult

        payload = self.store.ledger_begin(key)
        if payload is None:
            return None
        payload["rows"] = [{k: _dec(v) for k, v in r.items()} for r in payload["rows"]]
        return QueryResult(**payload)

    def complete(self, key: str, result) -> None:
        d = dict(result.__dict__)
        d["rows"] = [{k: _enc(v) for k, v in r.items()} for r in d["rows"]]
        self.store.ledger_complete(key, d)

    def abort(self, key: str) -> None:
        self.store.ledger_abort(key)
