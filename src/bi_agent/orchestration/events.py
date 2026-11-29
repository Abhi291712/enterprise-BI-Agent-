"""Persisted, replayable run events for SSE (v1.2 §14 API and execution contract).

Each run has an ordered event log. Event ids are monotonically increasing integers so a
client that reconnects with `Last-Event-ID: n` receives exactly the events after n.
Unverified numbers and model reasoning are never emitted - only lifecycle events and
the final, validated response.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field

EVENT_TYPES = {
    "turn.accepted", "context.resolved", "context.changed", "clarification.required", "metadata.retrieved",
    "query.validated", "query.running", "query.completed", "insight.generated", "approval.required",
    "response.completed", "workflow.failed", "workflow.cancelled",
}
TERMINAL = {"response.completed", "workflow.failed", "workflow.cancelled", "clarification.required"}


@dataclass
class RunLog:
    run_id: str
    owner: str
    permission_version: int = 0
    events: list[dict] = field(default_factory=list)
    status: str = "accepted"
    cancelled: bool = False
    cond: threading.Condition = field(default_factory=threading.Condition, repr=False)

    def emit(self, event: str, data: dict | None = None) -> dict:
        if event not in EVENT_TYPES:
            raise ValueError(f"unknown event {event}")
        with self.cond:
            e = {"id": len(self.events) + 1, "event": event, "data": data or {}}
            self.events.append(e)
            if event in TERMINAL:
                self.status = {"response.completed": "succeeded", "workflow.failed": "failed",
                               "workflow.cancelled": "cancelled", "clarification.required": "clarification"}[event]
            self.cond.notify_all()
            return e

    def after(self, last_id: int) -> list[dict]:
        with self.cond:
            return [e for e in self.events if e["id"] > last_id]

    def wait(self, last_id: int, timeout: float) -> list[dict]:
        with self.cond:
            self.cond.wait_for(lambda: len(self.events) > last_id or self.done, timeout=timeout)
            return [e for e in self.events if e["id"] > last_id]

    @property
    def done(self) -> bool:
        return self.status in ("succeeded", "failed", "cancelled", "clarification")
