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
from bi_agent.semantic.registry import METRICS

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
    # Data scope of the contents (the requester's RLS scope when the results were produced).
    scope_states: frozenset[str] | None = None
    scope_products: frozenset[str] | None = None
    metric_ids: frozenset[str] = frozenset()   # metrics whose data the report contains
    case_ids: frozenset[str] = frozenset()     # investigation cases whose data the report contains


def _covers(mine: frozenset[str] | None, theirs: frozenset[str] | None) -> bool:
    """None means unrestricted. A reader must be entitled to everything the report may contain."""
    if mine is None:
        return True
    return theirs is not None and theirs <= mine


def can_read(principal: Principal, rep: "Report") -> bool:
    """The reader must be entitled to EVERYTHING the report may contain: state and product scope,
    the roles of every restricted metric in it, and every investigation case in it (v1.2.3)."""
    if not (_covers(principal.allowed_states, rep.scope_states)
            and _covers(principal.allowed_products, rep.scope_products)):
        return False
    for mid in rep.metric_ids:
        m = METRICS.get(mid)
        if m is None or (m.restricted_roles and not (principal.roles & set(m.restricted_roles))):
            return False
    return rep.case_ids <= principal.fraud_cases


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
                     list(result_ids), title, doc, scope_states=principal.allowed_states,
                     scope_products=principal.allowed_products,
                     metric_ids=frozenset(self.store.results[r].metric_id for r in result_ids
                                          if self.store.results[r].metric_id),
                     case_ids=frozenset(self.store.results[r].case_id for r in result_ids
                                        if self.store.results[r].case_id))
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
        if not can_read(approver, rep):  # approving means reading: the approver must cover the data scope
            raise ReportError("this report contains data outside your entitlements")
        rep.approver, rep.decision_note = approver.principal_ref, note
        rep.state = ReportState.APPROVED if approve else ReportState.REJECTED
        if approve:
            rep.html = rep.html.replace("DRAFT - not approved for distribution.",
                                        f"Approved by {html.escape(approver.principal_ref)}.")
        return rep

    def visible(self, principal: Principal) -> list[tuple[Report, str]]:
        """Reports this principal may open, with why: their own, ones they decided, and drafts they
        can review (same rules as fetch). Used for the UI list / approver inbox."""
        out = []
        for rep in self.reports.values():
            try:
                self.fetch(principal, rep.report_id)
            except ReportError:
                continue
            if rep.requester == principal.principal_ref:
                why = "mine"
            elif rep.state == ReportState.DRAFT:
                why = "to_review"
            else:
                why = "decided"
            out.append((rep, why))
        return sorted(out, key=lambda x: x[0].created_at, reverse=True)

    def fetch(self, principal: Principal, report_id: str) -> Report:
        rep = self.reports.get(report_id)
        if rep is None:
            raise KeyError(report_id)
        # v1.2.2: retrieval is authorized on every read against CURRENT entitlements. Approvers no
        # longer read every report: only the requester, the deciding approver, or an approver
        # reviewing a draft - and in all cases only if they are entitled to the report's data scope.
        reviewer = principal.approver and rep.state == ReportState.DRAFT and principal.principal_ref != rep.requester
        if principal.principal_ref not in (rep.requester, rep.approver) and not reviewer:
            raise ReportError("not your report")
        if not can_read(principal, rep):
            raise ReportError("this report contains data outside your entitlements")
        stale = principal.permission_version != rep.requester_permission_version
        if principal.principal_ref == rep.requester and stale:
            raise ReportError("your permissions changed; regenerate the report")
        return rep
