"""Identity and authorization (v1.2 §07).

The LLM never decides access. A Principal is built from the authenticated identity
(in AWS: enterprise IdP -> IAM Identity Center -> identity-enhanced role session ->
Redshift Data API with trusted identity propagation). Scope is enforced twice:
1. here, before compilation, so an explicit out-of-scope ask is refused clearly;
2. in the executor, through row-level-security views, so omitted filters cannot widen access.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from bi_agent.contracts import AnalyticalRequest, FilterOp, ProposalRejected
from bi_agent.semantic.registry import METRICS


@dataclass(frozen=True)
class Principal:
    user_id: str
    roles: frozenset[str]
    allowed_states: frozenset[str] | None = None  # None = all states
    allowed_products: frozenset[str] | None = None
    fraud_cases: frozenset[str] = frozenset()  # open investigations this analyst is assigned to
    permission_version: int = 1
    approver: bool = False

    @property
    def principal_ref(self) -> str:
        return f"awsidc:{self.user_id}"


@dataclass
class AuthzDecision:
    allowed: bool
    reason: str = ""
    notes: list[str] = field(default_factory=list)


class Unauthorized(ProposalRejected):
    """Never retried or repaired."""


def authorize(principal: Principal, req: AnalyticalRequest) -> AuthzDecision:
    m = METRICS.get(req.metric_id)
    if m is None:
        raise Unauthorized("unknown metric")
    if m.restricted_roles and not (principal.roles & set(m.restricted_roles)):
        raise Unauthorized(f"your role is not authorized for {m.metric_id}")

    notes: list[str] = []
    if m.requires_case:
        if req.case_id is None or req.case_id not in principal.fraud_cases:
            raise Unauthorized("case-scoped access requires an assigned, open investigation")
    elif req.case_id is not None:
        raise Unauthorized("case_id applies only to case-scoped investigation metrics")

    state_filter = req.filter_for("state_code")
    if principal.allowed_states is not None:
        if state_filter and state_filter.op == FilterOp.IN:
            outside = set(state_filter.values) - principal.allowed_states
            if outside:
                raise Unauthorized(f"you are not authorized for {', '.join(sorted(outside))}")
        else:
            notes.append(
                "Results are limited to your authorized states: " + ", ".join(sorted(principal.allowed_states))
            )
    prod_filter = req.filter_for("product")
    if principal.allowed_products is not None and prod_filter and prod_filter.op == FilterOp.IN:
        outside = set(prod_filter.values) - principal.allowed_products
        if outside:
            raise Unauthorized(f"you are not authorized for {', '.join(sorted(outside))}")
    return AuthzDecision(True, notes=notes)


# Demo identities used by the API, tests and evaluation set.
DEMO_PRINCIPALS: dict[str, Principal] = {
    "cfo": Principal("cfo@bank.example", frozenset({"cfo"}), approver=True),
    "west_rm": Principal("west.manager@bank.example", frozenset({"regional_manager"}),
                         allowed_states=frozenset({"CA", "NV", "AZ"})),
    "ca_rm": Principal("ca.manager@bank.example", frozenset({"regional_manager"}),
                       allowed_states=frozenset({"CA"})),
    "analyst": Principal("analyst@bank.example", frozenset({"finance_analyst"})),
    "risk": Principal("risk@bank.example", frozenset({"risk_manager"}), approver=True),
    "fraud": Principal("fraud@bank.example", frozenset({"fraud_analyst"}), fraud_cases=frozenset({"CASE-1042"})),
}
