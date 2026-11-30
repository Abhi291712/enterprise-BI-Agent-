"""Static checks on the Terraform IAM and network boundaries (no AWS needed)."""

import json
from pathlib import Path

import hcl2
import pytest

TF = Path(__file__).resolve().parents[1] / "terraform"


def blocks(kind: str, rtype: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for f in TF.glob("*.tf"):
        with f.open() as fh:
            parsed = hcl2.load(fh)
        for blk in parsed.get(kind, []):
            for t, named in blk.items():
                if t.strip('"') != rtype:
                    continue
                for name, body in named.items():
                    out[name.strip('"')] = json.dumps(body)
    return out


@pytest.fixture(scope="module")
def docs():
    return blocks("data", "aws_iam_policy_document")


@pytest.fixture(scope="module")
def roles():
    return blocks("resource", "aws_iam_role")


def test_agent_cannot_assume_executor_or_query_role(docs, roles):
    agent = docs["agent"]
    assert "sts:AssumeRole" not in agent and "sts:SetContext" not in agent
    assert "redshift" not in agent.lower()
    trust = docs["query_trust"]
    assert "aws_iam_role.executor_task.arn" in trust
    assert "aws_iam_role.agent" not in trust
    # no other role trusts the agent role
    for name, body in roles.items():
        assert "aws_iam_role.agent.arn" not in body, name


def test_only_executor_task_can_obtain_query_credentials(docs):
    holders = [n for n, body in docs.items() if "aws_iam_role.query.arn" in body and "sts:AssumeRole" in body]
    assert holders == ["executor_task"]


def test_report_worker_has_no_warehouse_access(docs):
    worker = docs["report_worker"].lower()
    assert "redshift" not in worker and "sts:assumerole" not in worker
    assert "sqs:receivemessage" in worker


def test_redshift_reachable_only_from_executor():
    sgs = blocks("resource", "aws_security_group")
    rs = sgs["redshift"]
    assert "aws_security_group.executor.id" in rs and "aws_security_group.app.id" not in rs
    assert "aws_security_group.app.id" in sgs["executor"]  # executor ingress: API tasks only


def test_executor_is_a_separate_task_with_its_own_role():
    tds = blocks("resource", "aws_ecs_task_definition")
    assert "aws_iam_role.executor_task.arn" in tds["executor"]
    assert "aws_iam_role.agent.arn" in tds["api"]
    assert "aws_iam_role.report_worker.arn" in tds["report_worker"]
    assert "executor_task" not in tds["api"]


# ---------------------------------------------------------------- v1.2.2
def _statements(body: str) -> list[dict]:
    st = json.loads(body).get("statement", [])
    return st if isinstance(st, list) else [st]


def test_query_role_trust_requires_identity_center_context(docs):
    sts = _statements(docs["query_trust"])
    assume = [s for s in sts if "sts:AssumeRole" in json.dumps(s.get("actions"))]
    assert len(assume) == 1
    conds = json.dumps(assume[0].get("condition"))
    for key in ("identitycenter:InstanceArn", "identitycenter:ApplicationArn", "identitystore:IdentityStoreArn",
                "identitystore:UserId"):
        assert key in conds, key
    assert "StringEquals" in conds  # fails closed when the context key is absent
    for s in sts:  # every trust statement is conditioned on Identity Center
        assert "identitycenter:InstanceArn" in json.dumps(s.get("condition")), s.get("sid")


def test_s3_access_is_prefix_scoped(docs):
    def grants(doc):
        out = set()
        for s in _statements(docs[doc]):
            acts = json.dumps(s.get("actions"))
            res = json.dumps(s.get("resources"))
            if "s3:" in acts:
                for a in ("s3:GetObject", "s3:PutObject"):
                    if a in acts:
                        for prefix in ("results/*", "reports/*"):
                            if prefix in res:
                                out.add((a, prefix))
                        assert "artifacts.arn}/*" not in res, f"{doc}: bucket-wide object access"
        return out
    assert grants("agent") == {("s3:PutObject", "results/*"), ("s3:GetObject", "reports/*")}
    assert grants("report_worker") == {("s3:GetObject", "results/*"), ("s3:PutObject", "reports/*")}


def test_bucket_policy_tls_only_and_task_roles_only(docs):
    body = docs["artifacts_bucket"]
    assert "aws:SecureTransport" in body and "aws:PrincipalArn" in body
    assert "aws_iam_role.agent.arn" in body and "aws_iam_role.report_worker.arn" in body


def test_security_store_secret_is_executor_only(docs):
    assert "security_store" in docs["execution_executor_secrets"]
    assert "security_store" not in docs["execution_secrets"]


def test_tasks_run_in_production_mode():
    app = (TF / "app.tf").read_text()
    assert app.count('"BI_AGENT_ENV", value = "production"') == 2


# ---------------------------------------------------------------- v1.2.3
def test_report_worker_has_its_own_secretless_execution_role():
    app = (TF / "app.tf").read_text()
    worker = app[app.index('resource "aws_ecs_task_definition" "report_worker"'):]
    worker = worker[:worker.index("container_definitions")]
    assert "aws_iam_role.execution_worker.arn" in worker
    sec = (TF / "security.tf").read_text()
    assert 'resource "aws_iam_role_policy" "execution_worker' not in sec  # no secrets policy attached


def test_artifact_retention_rules():
    data = (TF / "data.tf").read_text()
    assert "result_artifact_retention_days" in data and "report_retention_days" in data
    assert 'prefix = "reports/"' in data and 'prefix = "results/"' in data
