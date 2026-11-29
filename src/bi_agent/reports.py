"""Executive report drafts with two-person approval (v1.2 §05, automation boundaries).

A report is assembled only from results the requester can still access (re-checked at
creation and again at delivery). It stays a draft until an authorized approver who is
NOT the requester approves it; rejected, expired or revoked approvals never publish.
"""

from __future__ import annotations

import html
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum

from bi_agent.conversation.store import ConversationStore
from bi_agent.security.authz import Principal

APPROVAL_TTL = timedelta(days=7)


class ReportState(str, Enum):
    DRAFT = "draft"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"


@dataclass
class Report:
    report_id: str
    requester: str
    requester_permission_version: int
    result_ids: list[str]
    title: str
    html: str
    state: ReportState = ReportState.DRAFT
    approver: str | None = None
    decision_note: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


class ReportError(PermissionError):
    pass


class ReportService:
    def __init__(self, store: ConversationStore):
        self.store = store
        self.reports: dict[str, Report] = {}

    def create(self, principal: Principal, result_ids: list[str], title: str) -> Report:
        sections = []
        for rid in result_ids:
            res = self.store.results.get(rid)
            if res is None or res.owner != principal.principal_ref:
                raise ReportError(f"result {rid} is not available to you")
            if res.permission_version != principal.permission_version:
                raise ReportError(f"result {rid} was produced under older permissions; re-run it first")
            head = "".join(f"<th>{html.escape(str(c))}</th>" for c in res.columns)
            body = "".join("<tr>" + "".join(f"<td>{html.escape(str(r.get(c)))}</td>" for c in res.columns) + "</tr>"
                           for r in res.rows[:50])
            sections.append(f"<section><h2>{html.escape(res.route.title())} result {rid}</h2>"
                            f"<p>Snapshot {html.escape(res.snapshot_id)} · queries {', '.join(res.query_ids)}</p>"
                            f"<table><tr>{head}</tr>{body}</table></section>")
        doc = (f"<html><head><title>{html.escape(title)}</title></head><body><h1>{html.escape(title)}</h1>"
               "<p><strong>DRAFT - not approved for distribution.</strong></p>" + "".join(sections) + "</body></html>")
        rep = Report(f"rep_{uuid.uuid4().hex[:10]}", principal.principal_ref, principal.permission_version,
                     list(result_ids), title, doc)
        self.reports[rep.report_id] = rep
        return rep

    def decide(self, approver: Principal, report_id: str, approve: bool, note: str = "") -> Report:
        rep = self.reports[report_id]
        if rep.state != ReportState.DRAFT:
            raise ReportError(f"report is already {rep.state.value}")
        if datetime.now(timezone.utc) - rep.created_at > APPROVAL_TTL:
            rep.state = ReportState.EXPIRED
            raise ReportError("approval window expired; regenerate the report")
        if approver.principal_ref == rep.requester:
            raise ReportError("the requester cannot approve their own report")
        if not approver.approver:
            raise ReportError("you are not an authorized report approver")
        rep.approver, rep.decision_note = approver.principal_ref, note
        rep.state = ReportState.APPROVED if approve else ReportState.REJECTED
        if approve:
            rep.html = rep.html.replace("DRAFT - not approved for distribution.",
                                        f"Approved by {html.escape(approver.principal_ref)}.")
        return rep

    def fetch(self, principal: Principal, report_id: str) -> Report:
        rep = self.reports.get(report_id)
        if rep is None:
            raise KeyError(report_id)
        if principal.principal_ref not in (rep.requester, rep.approver) and not principal.approver:
            raise ReportError("not your report")
        stale = principal.permission_version != rep.requester_permission_version
        if principal.principal_ref == rep.requester and stale:
            raise ReportError("your permissions changed; regenerate the report")
        return rep
