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
