"""Conversation, request and result stores with explicit lifecycles (v1.2 §13-14).

- Turns are accepted ATOMICALLY against `conversation_version` before any work starts:
  a second submission with a stale version gets a conflict (HTTP 409) and never runs SQL.
- `Idempotency-Key` makes a retried submission return the original turn.
- Request states: active (last successful), pending, clarification, failed, cancelled.
  Only a successful request becomes active context.
- A new turn arriving while a clarification is open cancels that clarification.
- Deleting a conversation removes visible history only; the audit ledger is separate.

In-memory with a lock here; Aurora PostgreSQL tables (row-level `SELECT ... FOR UPDATE`
on the conversation row) in production.
"""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum

from bi_agent.contracts import AnalyticalRequest, ContextChangeProposal


class RequestState(str, Enum):
    ACTIVE = "active"
    SUPERSEDED = "superseded"
    PENDING = "pending"
    CLARIFICATION = "clarification"
    FAILED = "failed"
    CANCELLED = "cancelled"


class TurnStatus(str, Enum):
    ACCEPTED = "accepted"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    CLARIFICATION = "clarification"
    FAILED = "failed"
    CANCELLED = "cancelled"
    REJECTED = "rejected"


class VersionConflict(Exception):
    def __init__(self, current: int):
        super().__init__(f"conversation is at version {current}")
        self.current = current


class NotFound(Exception):
    pass


class Forbidden(Exception):
    pass


@dataclass
class Turn:
    turn_id: str
    index: int
    question: str
    run_id: str
    kind: str = "question"  # question | undo | clarification_answer
    status: TurnStatus = TurnStatus.ACCEPTED
    request_id: str | None = None
    result_id: str | None = None
    answer: dict | None = None
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


@dataclass
class Conversation:
    conversation_id: str
    owner: str
    version: int = 0
    turns: list[Turn] = field(default_factory=list)
    active_request_id: str | None = None
    request_history: list[str] = field(default_factory=list)  # successful requests, oldest first
    pending_proposal: ContextChangeProposal | None = None
    pending_question: str | None = None
    pending_turn_id: str | None = None
    running_turn_id: str | None = None
    deleted: bool = False
    idempotency: dict[str, str] = field(default_factory=dict)  # key -> turn_id
    summary: str = ""


@dataclass
class StoredResult:
    result_id: str
    request_id: str
    owner: str
    permission_version: int
    snapshot_id: str
    rows: list[dict]
    columns: list[str]
    query_ids: list[str]
    route: str
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    metric_id: str | None = None   # drives restricted-metric checks on report readers (v1.2.3)
    case_id: str | None = None


class ConversationStore:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.conversations: dict[str, Conversation] = {}
        self.requests: dict[str, tuple[AnalyticalRequest, RequestState]] = {}
        self.results: dict[str, StoredResult] = {}

    # -- conversations ---------------------------------------------------------------
    def create(self, owner: str) -> Conversation:
        with self._lock:
            c = Conversation(f"conv_{uuid.uuid4().hex[:10]}", owner)
            self.conversations[c.conversation_id] = c
            return c

    def get(self, conversation_id: str, owner: str) -> Conversation:
        with self._lock:
            c = self.conversations.get(conversation_id)
            if c is None or c.deleted:
                raise NotFound(conversation_id)
            if c.owner != owner:
                raise Forbidden("conversation belongs to another user")
            return c

    def accept_turn(self, conversation_id: str, owner: str, expected_version: int, question: str,
                    idempotency_key: str | None, kind: str = "question") -> tuple[Turn, Conversation, bool]:
        """Atomically reserve a turn. Returns (turn, conversation, replayed)."""
        with self._lock:
            c = self.get(conversation_id, owner)
            if idempotency_key and idempotency_key in c.idempotency:
                tid = c.idempotency[idempotency_key]
                return next(t for t in c.turns if t.turn_id == tid), c, True
            if expected_version != c.version:
                raise VersionConflict(c.version)
            if c.running_turn_id is not None:
                raise VersionConflict(c.version)
            answering = kind == "question" and c.pending_proposal is not None
            if c.pending_turn_id and not answering:
                self._cancel_pending(c)
            turn = Turn(f"turn_{uuid.uuid4().hex[:10]}", len(c.turns), question, f"run_{uuid.uuid4().hex[:12]}",
                        kind=kind)
            c.turns.append(turn)
            c.version += 1
            c.running_turn_id = turn.turn_id
            if idempotency_key:
                c.idempotency[idempotency_key] = turn.turn_id
            return turn, c, False

    def cancel_pending(self, c: Conversation) -> None:
        with self._lock:
            self._cancel_pending(c)

    def _cancel_pending(self, c: Conversation) -> None:
        for t in c.turns:
            if t.turn_id == c.pending_turn_id and t.status == TurnStatus.CLARIFICATION:
                t.status = TurnStatus.CANCELLED
        c.pending_proposal = None
        c.pending_question = None
        c.pending_turn_id = None

    def finish_turn(self, c: Conversation, turn: Turn, status: TurnStatus, answer: dict | None = None,
                    request: AnalyticalRequest | None = None, result: StoredResult | None = None,
                    pending: ContextChangeProposal | None = None, pending_question: str | None = None) -> None:
        with self._lock:
            turn.status = status
            turn.answer = answer
            if request is not None:
                turn.request_id = request.request_id
                if status == TurnStatus.SUCCEEDED:
                    if c.active_request_id:
                        prev, _ = self.requests[c.active_request_id]
                        self.requests[c.active_request_id] = (prev, RequestState.SUPERSEDED)
                    self.requests[request.request_id] = (request, RequestState.ACTIVE)
                    c.active_request_id = request.request_id
                    if turn.kind == "undo":
                        # The undone request and the one it restores are both replaced by the
                        # re-validated copy, so a second undo steps further back (not a redo).
                        c.request_history = c.request_history[:-2]
                    c.request_history.append(request.request_id)
                else:
                    state = {TurnStatus.FAILED: RequestState.FAILED, TurnStatus.CANCELLED: RequestState.CANCELLED,
                             TurnStatus.REJECTED: RequestState.FAILED,
                             TurnStatus.CLARIFICATION: RequestState.CLARIFICATION}.get(status, RequestState.PENDING)
                    self.requests[request.request_id] = (request, state)
            if result is not None:
                turn.result_id = result.result_id
                self.results[result.result_id] = result
            if status == TurnStatus.CLARIFICATION:
                c.pending_proposal = pending
                c.pending_question = pending_question
                c.pending_turn_id = turn.turn_id
            elif turn.kind != "undo":
                c.pending_proposal = None
                c.pending_question = None
                c.pending_turn_id = None
            c.running_turn_id = None

    def active_request(self, c: Conversation) -> AnalyticalRequest | None:
        if not c.active_request_id:
            return None
        return self.requests[c.active_request_id][0]

    def previous_successful(self, c: Conversation) -> AnalyticalRequest | None:
        """The request before the active one (for undo)."""
        if len(c.request_history) < 2:
            return None
        return self.requests[c.request_history[-2]][0]

    def delete(self, conversation_id: str, owner: str) -> None:
        with self._lock:
            c = self.get(conversation_id, owner)
            c.deleted = True
            for t in c.turns:
                t.question = "[deleted]"
                t.answer = None
            for t in c.turns:  # result artifacts follow their own TTL; visible copies go now
                if t.result_id:
                    self.results.pop(t.result_id, None)
