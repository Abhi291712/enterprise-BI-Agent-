"""Schema RAG over governed metadata (v1.2 §04 "Metadata ingestion and retrieval").

Embeds metadata, never transactions: one entity-aware document per metric, dimension,
table and approved join, plus reviewed question->SQL examples published by the
feedback loop. Retrieval = authorization filter BEFORE search -> hybrid scoring
(BM25 keyword + dense similarity) -> relationship expansion over the approved join
graph -> bounded context.

The dense side uses a deterministic hashing embedder so tests run offline; production
swaps in Titan Text Embeddings V2 (1,024-d) via `Embedder` and pgvector for storage.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Protocol

from bi_agent.semantic.registry import APPROVED_JOINS, DIMENSIONS, METRICS, TABLE_COLUMNS

TOKEN = re.compile(r"[a-z0-9_]+")


def tokenize(text: str) -> list[str]:
    return TOKEN.findall(text.lower().replace("-", " "))


class Embedder(Protocol):
    def embed(self, text: str) -> list[float]: ...


class HashingEmbedder:
    dim = 256

    def embed(self, text: str) -> list[float]:
        v = [0.0] * self.dim
        toks = tokenize(text)
        for tok in toks + [a + "_" + b for a, b in zip(toks, toks[1:], strict=False)]:
            h = int(hashlib.md5(tok.encode()).hexdigest(), 16)
            v[h % self.dim] += 1.0 if (h >> 8) % 2 else -1.0
        n = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / n for x in v]


@dataclass
class MetaDoc:
    doc_id: str
    kind: str  # metric | dimension | table | join | example
    text: str
    domain: str | None = None
    restricted_roles: tuple[str, ...] = ()
    version: str = "v1"
    owner: str = "data-governance"
    refs: dict = field(default_factory=dict)


def build_corpus() -> list[MetaDoc]:
    docs: list[MetaDoc] = []
    for m in METRICS.values():
        docs.append(MetaDoc(
            f"metric:{m.metric_id}", "metric",
            f"metric {m.metric_id} {m.description}. synonyms: {', '.join(m.synonyms)}. "
            f"table {m.fact_table}. dimensions: {', '.join(m.allowed_dimensions)}",
            m.domain, m.restricted_roles, m.version, refs={"metric_id": m.metric_id, "table": m.fact_table}))
    for d in DIMENSIONS.values():
        docs.append(MetaDoc(f"dimension:{d.name}", "dimension",
                            f"dimension {d.name}: {d.description}. synonyms: {', '.join(d.synonyms)}. "
                            f"column {d.table}.{d.column}", refs={"table": d.table}))
    for t, cols in TABLE_COLUMNS.items():
        docs.append(MetaDoc(f"table:{t}", "table", f"table {t} columns: {', '.join(cols)}", refs={"table": t}))
    for (fact, dim), key in APPROVED_JOINS.items():
        docs.append(MetaDoc(f"join:{fact}:{dim}", "join", f"approved join {fact}.{key} = {dim}.{key} many_to_one",
                            refs={"tables": [fact, dim], "key": key}))
    return docs


class SchemaRetriever:
    def __init__(self, docs: list[MetaDoc] | None = None, embedder: Embedder | None = None):
        self.embedder = embedder or HashingEmbedder()
        self.docs: list[MetaDoc] = []
        self.vecs: list[list[float]] = []
        self.df: Counter = Counter()
        for d in docs or build_corpus():
            self.add(d)

    def add(self, doc: MetaDoc) -> None:
        self.docs.append(doc)
        self.vecs.append(self.embedder.embed(doc.text))
        self.df.update(set(tokenize(doc.text)))

    def remove(self, doc_id: str) -> None:
        for i, d in enumerate(self.docs):
            if d.doc_id == doc_id:
                self.df.subtract(set(tokenize(d.text)))
                del self.docs[i], self.vecs[i]
                return

    def _bm25(self, q: list[str], doc: MetaDoc, avg_len: float, k1: float = 1.2, b: float = 0.75) -> float:
        toks = tokenize(doc.text)
        tf = Counter(toks)
        n = len(self.docs)
        score = 0.0
        for term in q:
            if term not in tf:
                continue
            idf = math.log(1 + (n - self.df[term] + 0.5) / (self.df[term] + 0.5))
            score += idf * tf[term] * (k1 + 1) / (tf[term] + k1 * (1 - b + b * len(toks) / avg_len))
        return score

    def search(self, query: str, roles: frozenset[str], k: int = 8, alpha: float = 0.5) -> list[tuple[float, MetaDoc]]:
        visible = [(i, d) for i, d in enumerate(self.docs)
                   if not d.restricted_roles or roles & set(d.restricted_roles)]
        if not visible:
            return []
        q = tokenize(query)
        qv = self.embedder.embed(query)
        avg_len = sum(len(tokenize(d.text)) for _, d in visible) / len(visible)
        bm = {i: self._bm25(q, d, avg_len) for i, d in visible}
        top_bm = max(bm.values()) or 1.0
        scored = []
        for i, d in visible:
            dense = sum(a * b for a, b in zip(qv, self.vecs[i], strict=True))
            scored.append((alpha * bm[i] / top_bm + (1 - alpha) * max(dense, 0.0), d))
        scored.sort(key=lambda x: x[0], reverse=True)
        return scored[:k]

    def context_for(self, query: str, roles: frozenset[str], k: int = 8) -> dict:
        """Bounded context: top docs + required join edges for every table mentioned."""
        hits = self.search(query, roles, k)
        tables: set[str] = set()
        for _, d in hits:
            if "table" in d.refs:
                tables.add(d.refs["table"])
        joins = [d for d in self.docs if d.kind == "join" and set(d.refs["tables"]) & tables]
        examples = [d for _, d in hits if d.kind == "example"][:5]
        return {"docs": [d for _, d in hits], "joins": joins, "tables": sorted(tables), "examples": examples}
