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
from dataclasses import dataclass
from typing import Any

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS privacy_history (
        id TEXT PRIMARY KEY, principal TEXT NOT NULL, request_json TEXT NOT NULL,
        status TEXT NOT NULL, created_at DOUBLE PRECISION NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS privacy_history_principal ON privacy_history (principal)",
    """CREATE TABLE IF NOT EXISTS exec_ledger (
        idem_key TEXT PRIMARY KEY, status TEXT NOT NULL, payload TEXT, updated_at DOUBLE PRECISION NOT NULL,
        owner TEXT, fence INTEGER NOT NULL DEFAULT 0, lease_expires DOUBLE PRECISION NOT NULL DEFAULT 0,
        statement_id TEXT)""",
    """CREATE TABLE IF NOT EXISTS cancel_requests (
        run_id TEXT PRIMARY KEY, requested_at DOUBLE PRECISION NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS run_statements (
        run_id TEXT PRIMARY KEY, statements INTEGER NOT NULL, deadline DOUBLE PRECISION NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS entitlements (
        sub TEXT PRIMARY KEY, principal_json TEXT, permission_version INTEGER NOT NULL,
        active INTEGER NOT NULL, updated_at DOUBLE PRECISION NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS audit_log (
        seq BIGINT PRIMARY KEY, ts DOUBLE PRECISION NOT NULL, kind TEXT NOT NULL, principal TEXT NOT NULL,
        body TEXT NOT NULL, prev TEXT NOT NULL, hash TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS token_uses (
        jti TEXT PRIMARY KEY, uses INTEGER NOT NULL, expires_at DOUBLE PRECISION NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS run_budget (
        run_id TEXT PRIMARY KEY, principal TEXT NOT NULL, queries INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS principal_budget (
        principal TEXT NOT NULL, window_start BIGINT NOT NULL, queries INTEGER NOT NULL,
        PRIMARY KEY (principal, window_start))""",
]

LEASE_S = 30  # a running execution holds a lease; it is renewed by heartbeat and fenced on takeover


@dataclass(frozen=True)
class Claim:
    """Ownership of one logical execution. `fence` increases on every takeover."""
    key: str
    owner: str
    fence: int
    previous_statement: str | None = None  # left behind by a crashed owner: reconcile before re-running


class Refused(PermissionError):
    """A security decision said no (differencing, budget, token reuse)."""


class InProgress(RuntimeError):
    """The same logical query is executing elsewhere; the caller should retry or poll."""


class LeaseLost(RuntimeError):
    """This executor no longer owns the execution (lease expired and another replica took over)."""


class SecurityStore:
    """Backend-neutral logic; subclasses provide `_txn(lock_key)` and the SQL dialect."""

    placeholder = "?"

    # -- plumbing -------------------------------------------------------------------------
    @contextmanager
    def _txn(self, lock_key: str | None = None, write: bool = True) -> Iterator[Any]:  # pragma: no cover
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

    def pending_and_committed(self, principal: str) -> list[dict]:
        with self._txn(write=False) as cur:
            cur.execute(self._q("SELECT request_json FROM privacy_history WHERE principal = ? "
                                "AND status IN ('reserved', 'committed') ORDER BY created_at"), (principal,))
            return [json.loads(r[0]) for r in cur.fetchall()]

    def history(self, principal: str) -> list[dict]:
        with self._txn(write=False) as cur:
            cur.execute(self._q("SELECT request_json FROM privacy_history WHERE principal = ? "
                                "AND status = 'committed' ORDER BY created_at"), (principal,))
            return [json.loads(r[0]) for r in cur.fetchall()]

    # -- idempotency ledger with leases and fencing (v1.2.2+) -----------------------------
    def ledger_begin(self, key: str, owner: str, lease_s: float = LEASE_S) -> tuple[dict | None, Claim | None]:
        """Claim a logical execution.

        Returns (stored payload, None) for a completed replay, or (None, claim) when this caller
        now owns the execution. A live lease held by someone else raises InProgress. An EXPIRED
        lease is taken over with fence + 1, so the old owner can no longer complete or renew.
        """
        with self._txn(f"ledger:{key}") as cur:
            cur.execute(self._q("SELECT status, payload, fence, lease_expires, statement_id FROM exec_ledger "
                                "WHERE idem_key = ?"), (key,))
            row = cur.fetchone()
            now = time.time()
            if row is None:
                cur.execute(self._q("INSERT INTO exec_ledger (idem_key, status, payload, updated_at, owner, fence, "
                                    "lease_expires) VALUES (?, 'running', NULL, ?, ?, 1, ?)"),
                            (key, now, owner, now + lease_s))
                return None, Claim(key, owner, 1)
            status, payload, fence, lease_expires, statement = row
            if status == "done":
                return json.loads(payload), None
            if float(lease_expires) > now:
                raise InProgress("this query is already running")
            fence = int(fence) + 1
            cur.execute(self._q("UPDATE exec_ledger SET owner = ?, fence = ?, lease_expires = ?, updated_at = ?, "
                                "statement_id = NULL WHERE idem_key = ?"), (owner, fence, now + lease_s, now, key))
            return None, Claim(key, owner, fence, previous_statement=statement)

    def _fenced(self, cur, sql: str, params: tuple) -> None:
        cur.execute(self._q(sql), params)
        if cur.rowcount != 1:
            raise LeaseLost("execution lease lost to another executor")

    def ledger_heartbeat(self, claim: Claim, lease_s: float = LEASE_S) -> None:
        with self._txn() as cur:
            self._fenced(cur, "UPDATE exec_ledger SET lease_expires = ? WHERE idem_key = ? AND fence = ? "
                              "AND status = 'running'", (time.time() + lease_s, claim.key, claim.fence))

    def ledger_set_statement(self, claim: Claim, statement_id: str) -> None:
        """Record the warehouse statement id so a successor can reconcile (DescribeStatement/Cancel)."""
        with self._txn() as cur:
            self._fenced(cur, "UPDATE exec_ledger SET statement_id = ? WHERE idem_key = ? AND fence = ? "
                              "AND status = 'running'", (statement_id, claim.key, claim.fence))

    def ledger_complete(self, claim: Claim, payload: dict) -> None:
        with self._txn() as cur:
            self._fenced(cur, "UPDATE exec_ledger SET status = 'done', payload = ?, updated_at = ? "
                              "WHERE idem_key = ? AND fence = ? AND status = 'running'",
                         (json.dumps(payload, default=str), time.time(), claim.key, claim.fence))

    def ledger_abort(self, claim: Claim) -> None:
        with self._txn() as cur:
            cur.execute(self._q("DELETE FROM exec_ledger WHERE idem_key = ? AND fence = ? AND status = 'running'"),
                        (claim.key, claim.fence))

    # -- cross-replica cancellation --------------------------------------------------------
    def request_cancel(self, run_id: str) -> None:
        with self._txn() as cur:
            cur.execute(self._q("DELETE FROM cancel_requests WHERE run_id = ?"), (run_id,))
            cur.execute(self._q("INSERT INTO cancel_requests (run_id, requested_at) VALUES (?, ?)"),
                        (run_id, time.time()))

    def is_cancelled(self, run_id: str) -> bool:
        with self._txn(write=False) as cur:
            cur.execute(self._q("SELECT 1 FROM cancel_requests WHERE run_id = ?"), (run_id,))
            return cur.fetchone() is not None

    # -- physical statement budget + shared run deadline ------------------------------------
    def consume_statements(self, run_id: str, n: int, limit: int, deadline_s: float) -> float:
        """Charge `n` warehouse statements (queries, privacy probes, population queries, retries)
        to the run. Returns the seconds left before the run's shared deadline."""
        now = time.time()
        with self._txn(f"stmts:{run_id}") as cur:
            cur.execute(self._q("SELECT statements, deadline FROM run_statements WHERE run_id = ?"), (run_id,))
            row = cur.fetchone()
            used, deadline = (row[0], float(row[1])) if row else (0, now + deadline_s)
            if now >= deadline:
                raise Refused("run deadline exceeded")
            if used + n > limit:
                raise Refused(f"run warehouse statement budget of {limit} exhausted")
            if row:
                cur.execute(self._q("UPDATE run_statements SET statements = ? WHERE run_id = ?"), (used + n, run_id))
            else:
                cur.execute(self._q("INSERT INTO run_statements (run_id, statements, deadline) VALUES (?, ?, ?)"),
                            (run_id, n, deadline))
            return deadline - now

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


    # -- persistent entitlements ------------------------------------------------------------
    def entitlement_get(self, sub: str) -> tuple[dict | None, int, bool] | None:
        with self._txn(write=False) as cur:
            cur.execute(self._q("SELECT principal_json, permission_version, active FROM entitlements WHERE sub = ?"),
                        (sub,))
            row = cur.fetchone()
        if row is None:
            return None
        return (json.loads(row[0]) if row[0] else None), int(row[1]), bool(row[2])

    def entitlement_put(self, sub: str, principal: dict | None, active: bool, only_if_absent: bool = False) -> int:
        """Insert or change an entitlement; every change bumps permission_version atomically."""
        with self._txn(f"ent:{sub}") as cur:
            cur.execute(self._q("SELECT permission_version FROM entitlements WHERE sub = ?"), (sub,))
            row = cur.fetchone()
            if row and only_if_absent:
                return int(row[0])
            version = int(row[0]) + 1 if row else int((principal or {}).get("permission_version", 1))
            body = json.dumps({**(principal or {}), "permission_version": version}) if principal else None
            if row:
                cur.execute(self._q("UPDATE entitlements SET principal_json = ?, permission_version = ?, active = ?, "
                                    "updated_at = ? WHERE sub = ?"), (body, version, int(active), time.time(), sub))
            else:
                cur.execute(self._q("INSERT INTO entitlements (sub, principal_json, permission_version, active, "
                                    "updated_at) VALUES (?, ?, ?, ?, ?)"),
                            (sub, body, version, int(active), time.time()))
            return version

    # -- centralized hash-chained audit -------------------------------------------------------
    def audit_append(self, kind: str, principal: str, data: dict) -> dict:
        with self._txn("audit") as cur:  # one global chain: appends are serialized
            cur.execute("SELECT seq, hash FROM audit_log ORDER BY seq DESC LIMIT 1")
            row = cur.fetchone()
            seq, prev = (int(row[0]) + 1, row[1]) if row else (0, "0" * 64)
            body = {"seq": seq, "ts": time.time(), "kind": kind, "principal": principal, "data": data, "prev": prev}
            text = json.dumps(body, sort_keys=True, default=str)
            digest = hashlib.sha256(text.encode()).hexdigest()
            cur.execute(self._q("INSERT INTO audit_log (seq, ts, kind, principal, body, prev, hash) "
                                "VALUES (?, ?, ?, ?, ?, ?, ?)"), (seq, body["ts"], kind, principal, text, prev, digest))
            return {**json.loads(text), "hash": digest}

    def audit_events(self, principal: str | None = None) -> list[dict]:
        with self._txn(write=False) as cur:
            if principal is None:
                cur.execute("SELECT body, hash FROM audit_log ORDER BY seq")
            else:
                cur.execute(self._q("SELECT body, hash FROM audit_log WHERE principal = ? ORDER BY seq"), (principal,))
            return [{**json.loads(b), "hash": h} for b, h in cur.fetchall()]

    def audit_verify(self) -> bool:
        prev = "0" * 64
        for e in self.audit_events():
            body = {k: v for k, v in e.items() if k != "hash"}
            if body["prev"] != prev:
                return False
            if hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest() != e["hash"]:
                return False
            prev = e["hash"]
        return True

    # -- retention (docs/v1.2.3-hardening.md) ----------------------------------------------------
    def purge(self, now: float | None = None, privacy_history_days: int = 800, ledger_days: int = 7,
              run_days: int = 2) -> dict:
        """Delete expired operational state. Privacy history is kept long enough to cover every
        published snapshot a user could still query (default ~26 months); audit is never purged
        here - it is exported to S3 Object Lock on its own schedule."""
        now = now or time.time()
        out = {}
        with self._txn() as cur:
            for table, where, arg in (
                ("token_uses", "expires_at < ?", now),
                ("exec_ledger", "status = 'done' AND updated_at < ?", now - ledger_days * 86400),
                ("cancel_requests", "requested_at < ?", now - run_days * 86400),
                ("run_statements", "deadline < ?", now - run_days * 86400),
                ("principal_budget", "window_start < ?", now - run_days * 86400),
                ("privacy_history", "created_at < ?", now - privacy_history_days * 86400),
            ):
                cur.execute(self._q(f"DELETE FROM {table} WHERE {where}"), (arg,))
                out[table] = cur.rowcount
        return out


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
    def _txn(self, lock_key: str | None = None, write: bool = True) -> Iterator[sqlite3.Cursor]:
        con = self._connect()
        try:
            # writers take the database write lock (serialized across processes); readers do not
            con.execute("BEGIN IMMEDIATE" if write else "BEGIN")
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
    def _txn(self, lock_key: str | None = None, write: bool = True) -> Iterator[Any]:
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

    def __init__(self, store: SecurityStore, owner: str):
        self.store = store
        self.owner = owner

    def begin(self, key: str):
        from bi_agent.executor import QueryResult

        payload, claim = self.store.ledger_begin(key, self.owner)
        if payload is None:
            return None, claim
        payload["rows"] = [{k: _dec(v) for k, v in r.items()} for r in payload["rows"]]
        return QueryResult(**payload), None

    def heartbeat(self, claim: Claim) -> None:
        self.store.ledger_heartbeat(claim)

    def set_statement(self, claim: Claim, statement_id: str) -> None:
        self.store.ledger_set_statement(claim, statement_id)

    def complete(self, claim: Claim, result) -> None:
        d = dict(result.__dict__)
        d["rows"] = [{k: _enc(v) for k, v in r.items()} for r in d["rows"]]
        self.store.ledger_complete(claim, d)

    def abort(self, claim: Claim) -> None:
        self.store.ledger_abort(claim)


class StoreAudit:
    """Executor audit trail in the shared store: one hash chain across all replicas (regional scale).
    Global scale partitions the chain per cell (docs/architecture.md section 16.7)."""

    def __init__(self, store: SecurityStore):
        self.store = store

    def record(self, kind: str, principal_ref: str, **data: object) -> dict:
        return self.store.audit_append(kind, principal_ref, data)

    @property
    def events(self) -> list[dict]:
        return self.store.audit_events()

    def for_principal(self, principal_ref: str) -> list[dict]:
        return self.store.audit_events(principal_ref)

    def verify(self) -> bool:
        return self.store.audit_verify()
