"""v1.2.2: report (artifact) retrieval is authorized on every read against the data scope."""

import pytest

from bi_agent.conversation.store import ConversationStore, StoredResult
from bi_agent.reports import ReportError, ReportService
from bi_agent.security.authz import Principal

WEST = Principal("west@bank.example", frozenset({"regional_manager"}), allowed_states=frozenset({"CA", "NV"}))
CA_APPROVER = Principal("ca.boss@bank.example", frozenset({"regional_manager"}),
                        allowed_states=frozenset({"CA"}), approver=True)
CFO = Principal("cfo@bank.example", frozenset({"cfo"}), approver=True)
OTHER = Principal("other@bank.example", frozenset({"finance_analyst"}))


@pytest.fixture
def svc():
    store = ConversationStore()
    store.results["r1"] = StoredResult("r1", "q1", WEST.principal_ref, WEST.permission_version, "v2026q3_1",
                                       [{"state_code": "NV", "value": 1}], ["state_code", "value"], ["q"], "certified")
    return ReportService(store)


def test_narrow_approver_cannot_read_or_approve_wider_report(svc):
    rep = svc.create(WEST, ["r1"], "t")
    with pytest.raises(ReportError, match="outside your entitlements"):
        svc.fetch(CA_APPROVER, rep.report_id)
    with pytest.raises(ReportError, match="outside your entitlements"):
        svc.decide(CA_APPROVER, rep.report_id, True)


def test_unrelated_user_cannot_read(svc):
    rep = svc.create(WEST, ["r1"], "t")
    with pytest.raises(ReportError):
        svc.fetch(OTHER, rep.report_id)


def test_approvers_lose_access_after_decision_unless_deciding(svc):
    rep = svc.create(WEST, ["r1"], "t")
    svc.fetch(CFO, rep.report_id)  # reviewing a draft
    other_approver = Principal("risk@bank.example", frozenset({"risk_manager"}), approver=True)
    svc.decide(CFO, rep.report_id, True)
    assert svc.fetch(CFO, rep.report_id).state.value == "approved"
    with pytest.raises(ReportError, match="not your report"):
        svc.fetch(other_approver, rep.report_id)  # no blanket approver read access
