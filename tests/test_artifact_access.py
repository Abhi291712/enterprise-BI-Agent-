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


def test_restricted_metric_report_needs_metric_role(svc):
    fraud = Principal("fraud@bank.example", frozenset({"fraud_analyst"}), fraud_cases=frozenset({"CASE-1042"}))
    svc.store.results["r2"] = StoredResult("r2", "q2", fraud.principal_ref, fraud.permission_version, "v2026q3_1",
                                           [{"value": 1}], ["value"], ["q"], "certified", metric_id="fraud_loss")
    rep = svc.create(fraud, ["r2"], "fraud")
    finance_approver = Principal("fin@bank.example", frozenset({"finance_analyst"}), approver=True)
    with pytest.raises(ReportError, match="outside your entitlements"):
        svc.decide(finance_approver, rep.report_id, True)  # approver lacks a fraud role
    svc.fetch(CFO, rep.report_id)  # cfo is in fraud_loss.restricted_roles


def test_case_report_readable_only_with_the_case(svc):
    fraud = Principal("fraud@bank.example", frozenset({"fraud_analyst"}), fraud_cases=frozenset({"CASE-1042"}))
    svc.store.results["r3"] = StoredResult("r3", "q3", fraud.principal_ref, fraud.permission_version, "v2026q3_1",
                                           [{"value": 1}], ["value"], ["q"], "certified",
                                           metric_id="case_fraud_loss", case_id="CASE-1042")
    rep = svc.create(fraud, ["r3"], "case")
    lead = Principal("lead@bank.example", frozenset({"fraud_analyst"}), approver=True,
                     fraud_cases=frozenset({"CASE-2077"}))
    with pytest.raises(ReportError, match="outside your entitlements"):
        svc.fetch(lead, rep.report_id)  # fraud role, but not assigned to this case
