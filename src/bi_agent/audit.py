"""Tamper-evident audit ledger (v1.2 §14 storage lifecycles).

Separate from user-deletable conversation history: deleting a chat never deletes
these events. Each record carries the SHA-256 of the previous one, so any edit or
removal breaks the chain and `verify()` detects it. In AWS this is an append-only
table plus CloudTrail (`onBehalfOf` carries the Identity Center user).
"""

from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone


@dataclass
class AuditLedger:
    events: list[dict] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def record(self, kind: str, principal_ref: str, **data: object) -> dict:
        with self._lock:
            prev = self.events[-1]["hash"] if self.events else "0" * 64
            body = {"seq": len(self.events), "ts": datetime.now(timezone.utc).isoformat(), "kind": kind,
                    "principal": principal_ref, "data": data, "prev": prev}
            body["hash"] = hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()
            self.events.append(body)
            return body

    def verify(self) -> bool:
        prev = "0" * 64
        for e in self.events:
            body = {k: v for k, v in e.items() if k != "hash"}
            if body["prev"] != prev:
                return False
            digest = hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()
            if digest != e["hash"]:
                return False
            prev = e["hash"]
        return True

    def for_principal(self, principal_ref: str) -> list[dict]:
        return [e for e in self.events if e["principal"] == principal_ref]
