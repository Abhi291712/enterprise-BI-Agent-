"""Exact, version-aware result cache (v1.2 §08 "Caching contract").

key = hash(auth_scope, permission_version, metric_id, metric_version, normalized_filters,
           date_range, schema_version, snapshot_id, query_hash)

Never keyed on embedding similarity: "California revenue" and "Texas revenue" embed
alike and must not share a result. Any permission, metric, schema or snapshot change
produces a new key, so stale entries are unreachable; TTL bounds retention.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass, field

from bi_agent.contracts import AnalyticalRequest
from bi_agent.security.authz import Principal

SCHEMA_VERSION = "2026.11"


def cache_key(principal: Principal, req: AnalyticalRequest, query_hash: str) -> str:
    scope = {"states": sorted(principal.allowed_states) if principal.allowed_states is not None else "*",
             "products": sorted(principal.allowed_products) if principal.allowed_products is not None else "*",
             "roles": sorted(principal.roles)}
    payload = {
        "auth_scope": scope, "permission_version": principal.permission_version, "metric_id": req.metric_id,
        "metric_version": req.metric_version,
        "filters": [[f.dimension, f.op.value, sorted(f.values)]
                    for f in sorted(req.filters, key=lambda f: f.dimension)],
        "dims": list(req.dimensions), "range": [str(req.start), str(req.end_exclusive)],
        "comparison": req.comparison.model_dump(mode="json") if req.comparison else None,
        "ranking": req.ranking.model_dump() if req.ranking else None, "granularity": req.time_granularity,
        "schema_version": SCHEMA_VERSION, "snapshot_id": req.snapshot_id, "query_hash": query_hash,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


@dataclass
class ResultCache:
    ttl_s: float = 900
    _data: dict[str, tuple[float, object]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    hits: int = 0
    misses: int = 0

    def get(self, key: str):
        with self._lock:
            item = self._data.get(key)
            if item and time.monotonic() - item[0] < self.ttl_s:
                self.hits += 1
                return item[1]
            self._data.pop(key, None)
            self.misses += 1
            return None

    def put(self, key: str, value: object) -> None:
        with self._lock:
            self._data[key] = (time.monotonic(), value)
