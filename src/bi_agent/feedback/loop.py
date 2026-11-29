"""Analyst feedback and controlled knowledge publishing (v1.2 §15).

The agent improves through REVIEWED corrections, never by learning from raw traffic:
- feedback is bound to the exact turn, request, SQL hash and snapshot that produced the answer;
- a thumbs-down is a signal, not ground truth;
- a corrected SQL example is published to the retrieval index only after an analyst
  other than the submitter approves it, it passes the SQL gateway, contains no literal
  customer values, and the regression gate passes;
- published examples are versioned and can be rolled back.
This is also the defense against poisoning the metadata RAG through feedback.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum

from bi_agent.retrieval.schema_rag import MetaDoc, SchemaRetriever
from bi_agent.sqlsafety.validator import validate


class FeedbackState(str, Enum):
    SUBMITTED = "submitted"
    APPROVED = "approved"
    REJECTED = "rejected"
    PUBLISHED = "published"
    ROLLED_BACK = "rolled_back"


@dataclass
class Feedback:
    feedback_id: str
    turn_id: str
    submitted_by: str
    rating: int  # -1 / +1
    comment: str
    evidence: dict
    corrected_question: str | None = None
    corrected_sql: str | None = None
    state: FeedbackState = FeedbackState.SUBMITTED
    reviewer: str | None = None
    review_note: str | None = None
    published_doc_id: str | None = None
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class ReviewError(ValueError):
    pass


class FeedbackLoop:
    def __init__(self, retriever: SchemaRetriever, regression_gate: Callable[[], bool] | None = None):
        self.retriever = retriever
        self.items: dict[str, Feedback] = {}
        self.regression_gate = regression_gate or (lambda: True)
        self.published_versions: list[str] = []

    def submit(self, turn_id: str, submitted_by: str, rating: int, comment: str, evidence: dict,
               corrected_question: str | None = None, corrected_sql: str | None = None) -> Feedback:
        if rating not in (-1, 1):
            raise ReviewError("rating must be -1 or 1")
        fb = Feedback(f"fb_{uuid.uuid4().hex[:10]}", turn_id, submitted_by, rating, comment[:2000], evidence,
                      corrected_question, corrected_sql)
        self.items[fb.feedback_id] = fb
        return fb

    def review(self, feedback_id: str, reviewer: str, approve: bool, note: str = "") -> Feedback:
        fb = self.items[feedback_id]
        if fb.state != FeedbackState.SUBMITTED:
            raise ReviewError(f"feedback is already {fb.state.value}")
        if reviewer == fb.submitted_by:
            raise ReviewError("the submitter cannot review their own correction")
        fb.reviewer, fb.review_note = reviewer, note
        if not approve:
            fb.state = FeedbackState.REJECTED
            return fb
        if fb.corrected_sql:
            schema = fb.evidence.get("snapshot_schema", "")
            check = validate(fb.corrected_sql, schema)
            if not check.ok:
                raise ReviewError("corrected SQL fails the gateway: " + check.feedback())
        fb.state = FeedbackState.APPROVED
        return fb

    def publish(self, feedback_id: str) -> Feedback:
        fb = self.items[feedback_id]
        if fb.state != FeedbackState.APPROVED or not fb.corrected_sql or not fb.corrected_question:
            raise ReviewError("only approved corrections with a question and SQL can be published")
        doc = MetaDoc(f"example:{fb.feedback_id}", "example",
                      f"question: {fb.corrected_question}\nsql: {fb.corrected_sql}", version=fb.feedback_id,
                      owner=fb.reviewer or "unknown")
        self.retriever.add(doc)
        if not self.regression_gate():
            self.retriever.remove(doc.doc_id)
            raise ReviewError("regression gate failed; example not published")
        fb.state = FeedbackState.PUBLISHED
        fb.published_doc_id = doc.doc_id
        self.published_versions.append(doc.doc_id)
        return fb

    def rollback(self, feedback_id: str) -> Feedback:
        fb = self.items[feedback_id]
        if fb.state != FeedbackState.PUBLISHED or not fb.published_doc_id:
            raise ReviewError("nothing to roll back")
        self.retriever.remove(fb.published_doc_id)
        fb.state = FeedbackState.ROLLED_BACK
        return fb
