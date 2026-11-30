resource "aws_kms_key" "main" {
  description             = "bi-agent data, logs and artifacts"
  enable_key_rotation     = true
  deletion_window_in_days = 30
}

resource "aws_security_group" "alb" {
  name        = "bi-agent-alb"
  description = "Internal ALB; reachable from the corporate network only"
  vpc_id      = aws_vpc.main.id

  ingress {
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = [var.vpc_cidr]
  }

  egress {
    from_port   = 8000
    to_port     = 8000
    protocol    = "tcp"
    cidr_blocks = [var.vpc_cidr]
  }
}

resource "aws_security_group" "app" {
  name        = "bi-agent-app"
  description = "API + agent tasks: Bedrock, Aurora state, executor; no warehouse access"
  vpc_id      = aws_vpc.main.id

  ingress {
    from_port       = 8000
    to_port         = 8000
    protocol        = "tcp"
    security_groups = [aws_security_group.alb.id]
  }

  egress {
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = [var.vpc_cidr]
  }

  egress {
    from_port   = 8100
    to_port     = 8100
    protocol    = "tcp"
    cidr_blocks = [var.vpc_cidr]
  }

  egress {
    from_port   = 5432
    to_port     = 5432
    protocol    = "tcp"
    cidr_blocks = [var.vpc_cidr]
  }

  egress {
    from_port       = 443
    to_port         = 443
    protocol        = "tcp"
    prefix_list_ids = [aws_vpc_endpoint.s3.prefix_list_id]
  }
}

resource "aws_security_group" "executor" {
  name        = "bi-agent-executor"
  description = "SQL executor: reachable only from the API tasks, the only path to Redshift"
  vpc_id      = aws_vpc.main.id

  ingress {
    from_port       = 8100
    to_port         = 8100
    protocol        = "tcp"
    security_groups = [aws_security_group.app.id]
  }

  egress {
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = [var.vpc_cidr]
  }

  egress {
    from_port   = 5432
    to_port     = 5439
    protocol    = "tcp"
    cidr_blocks = [var.vpc_cidr]
  }
}

resource "aws_security_group" "worker" {
  name        = "bi-agent-report-worker"
  description = "Report renderer: SQS, S3 and KMS only"
  vpc_id      = aws_vpc.main.id

  egress {
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = [var.vpc_cidr]
  }

  egress {
    from_port       = 443
    to_port         = 443
    protocol        = "tcp"
    prefix_list_ids = [aws_vpc_endpoint.s3.prefix_list_id]
  }
}

resource "aws_security_group" "redshift" {
  name        = "bi-agent-redshift"
  description = "Warehouse: executor tasks only"
  vpc_id      = aws_vpc.main.id

  ingress {
    from_port       = 5439
    to_port         = 5439
    protocol        = "tcp"
    security_groups = [aws_security_group.executor.id]
  }
}

resource "aws_security_group" "aurora" {
  name        = "bi-agent-aurora"
  description = "State store: API (conversations, checkpoints) and executor (ledger, query history)"
  vpc_id      = aws_vpc.main.id

  ingress {
    from_port       = 5432
    to_port         = 5432
    protocol        = "tcp"
    security_groups = [aws_security_group.app.id, aws_security_group.executor.id]
  }
}

resource "aws_secretsmanager_secret" "executor_service" {
  name       = "bi-agent/${var.environment}/executor-service-auth"
  kms_key_id = aws_kms_key.main.arn
}

resource "aws_secretsmanager_secret" "api_client" {
  name       = "bi-agent/${var.environment}/api-token-exchange-client"
  kms_key_id = aws_kms_key.main.arn
}

# v1.2.2: PostgreSQL DSN of the shared executor security store (privacy history, reservations,
# idempotency ledger, token use counters, execution budgets) on Aurora. Executor-only.
resource "aws_secretsmanager_secret" "security_store" {
  name       = "bi-agent/${var.environment}/executor-security-store-dsn"
  kms_key_id = aws_kms_key.main.arn
}

data "aws_iam_policy_document" "ecs_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "execution" {
  name               = "bi-agent-${var.environment}-execution"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

resource "aws_iam_role_policy_attachment" "execution" {
  role       = aws_iam_role.execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

data "aws_iam_policy_document" "execution_secrets" {
  statement {
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [aws_secretsmanager_secret.executor_service.arn, aws_secretsmanager_secret.api_client.arn]
  }

  statement {
    actions   = ["kms:Decrypt"]
    resources = [aws_kms_key.main.arn]
  }
}

# Separate execution role for the executor task so only it can pull the security-store DSN.
resource "aws_iam_role" "execution_executor" {
  name               = "bi-agent-${var.environment}-execution-executor"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

resource "aws_iam_role_policy_attachment" "execution_executor" {
  role       = aws_iam_role.execution_executor.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

data "aws_iam_policy_document" "execution_executor_secrets" {
  statement {
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [aws_secretsmanager_secret.executor_service.arn, aws_secretsmanager_secret.security_store.arn]
  }

  statement {
    actions   = ["kms:Decrypt"]
    resources = [aws_kms_key.main.arn]
  }
}

resource "aws_iam_role_policy" "execution_executor_secrets" {
  role   = aws_iam_role.execution_executor.id
  policy = data.aws_iam_policy_document.execution_executor_secrets.json
}

# v1.2.3: the report worker gets its own execution role with NO secrets: it previously shared the
# API's execution role, which can read the API's token-exchange client secret.
resource "aws_iam_role" "execution_worker" {
  name               = "bi-agent-${var.environment}-execution-worker"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

resource "aws_iam_role_policy_attachment" "execution_worker" {
  role       = aws_iam_role.execution_worker.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

resource "aws_iam_role_policy" "execution_secrets" {
  role   = aws_iam_role.execution.id
  policy = data.aws_iam_policy_document.execution_secrets.json
}

# ---------------------------------------------------------------- agent (API task)
# Model inference, artifacts and queueing only. It cannot assume the executor or query
# roles and has no Redshift permissions: data is reachable only through the executor service.
resource "aws_iam_role" "agent" {
  name               = "bi-agent-${var.environment}-agent"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

data "aws_iam_policy_document" "agent" {
  statement {
    sid       = "ApprovedModelsOnly"
    actions   = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream", "bedrock:ApplyGuardrail"]
    resources = length(var.allowed_model_arns) > 0 ? var.allowed_model_arns : ["arn:aws:bedrock:${var.region}::foundation-model/none"]
  }

  # v1.2.2: prefix-scoped. The API writes authorized result artifacts and reads rendered
  # reports (which it streams only after an authorization check on every read). It never
  # hands out presigned URLs and cannot read other prefixes.
  statement {
    sid       = "WriteResultArtifacts"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.artifacts.arn}/results/*"]
  }

  statement {
    sid       = "ReadRenderedReports"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.artifacts.arn}/reports/*"]
  }

  statement {
    sid       = "ReportQueue"
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.reports.arn]
  }

  statement {
    sid       = "Kms"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
    resources = [aws_kms_key.main.arn]
  }
}

resource "aws_iam_role_policy" "agent" {
  role   = aws_iam_role.agent.id
  policy = data.aws_iam_policy_document.agent.json
}

# ---------------------------------------------------------------- executor task
resource "aws_iam_role" "executor_task" {
  name               = "bi-agent-${var.environment}-executor-task"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

data "aws_iam_policy_document" "executor_task" {
  statement {
    sid       = "IdentityEnhancedQuerySession"
    actions   = ["sts:AssumeRole", "sts:SetContext"]
    resources = [aws_iam_role.query.arn]
  }

  statement {
    sid       = "KmsForLedger"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
    resources = [aws_kms_key.main.arn]
  }
}

resource "aws_iam_role_policy" "executor_task" {
  role   = aws_iam_role.executor_task.id
  policy = data.aws_iam_policy_document.executor_task.json
}

# ---------------------------------------------------------------- identity-enhanced query role
# Assumable ONLY by the executor task role, with sts:SetContext carrying the user's
# Identity Center context, so Redshift applies RLS, masking and grants to the real user.
#
# v1.2.2: the trust policy REQUIRES a trusted identity context. AssumeRole must carry an
# Identity Center context assertion (ProvidedContexts, provider
# arn:aws:iam::aws:contextProvider/IdentityCenter) from THIS instance and application, for a
# user in THIS identity store. StringEquals on a missing key evaluates to false, so a call
# without identity context is denied. Validated by static tests only - not against AWS.
data "aws_iam_policy_document" "query_trust" {
  statement {
    sid     = "AssumeOnlyWithIdentityCenterContext"
    actions = ["sts:AssumeRole"]
    principals {
      type        = "AWS"
      identifiers = [aws_iam_role.executor_task.arn]
    }
    condition {
      test     = "StringEquals"
      variable = "identitycenter:InstanceArn"
      values   = [var.identity_center_instance_arn]
    }
    condition {
      test     = "StringEquals"
      variable = "identitycenter:ApplicationArn"
      values   = [var.identity_center_application_arn]
    }
    condition {
      test     = "StringEquals"
      variable = "identitystore:IdentityStoreArn"
      values   = [var.identity_store_arn]
    }
    condition {
      test     = "Null"
      variable = "identitystore:UserId"
      values   = ["false"]
    }
  }

  statement {
    sid     = "SetContextOnlyWithIdentityCenterContext"
    actions = ["sts:SetContext"]
    principals {
      type        = "AWS"
      identifiers = [aws_iam_role.executor_task.arn]
    }
    condition {
      test     = "StringEquals"
      variable = "identitycenter:InstanceArn"
      values   = [var.identity_center_instance_arn]
    }
  }
}

resource "aws_iam_role" "query" {
  name               = "bi-agent-${var.environment}-query"
  assume_role_policy = data.aws_iam_policy_document.query_trust.json
}

data "aws_iam_policy_document" "query" {
  statement {
    sid       = "DataApiOnWorkgroup"
    actions   = ["redshift-data:ExecuteStatement"]
    resources = [aws_redshiftserverless_workgroup.main.arn]
  }

  statement {
    sid       = "OwnStatementsReadback"
    actions   = ["redshift-data:DescribeStatement", "redshift-data:GetStatementResult", "redshift-data:CancelStatement"]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "query" {
  role   = aws_iam_role.query.id
  policy = data.aws_iam_policy_document.query.json
}

# ---------------------------------------------------------------- report worker
# Renders reports from already-authorized result artifacts. No Redshift, no executor.
resource "aws_iam_role" "report_worker" {
  name               = "bi-agent-${var.environment}-report-worker"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

data "aws_iam_policy_document" "report_worker" {
  statement {
    sid       = "ConsumeReportJobs"
    actions   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility"]
    resources = [aws_sqs_queue.reports.arn]
  }

  statement {
    sid       = "ReadResultArtifacts"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.artifacts.arn}/results/*"]
  }

  statement {
    sid       = "WriteReports"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.artifacts.arn}/reports/*"]
  }

  statement {
    sid       = "Kms"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
    resources = [aws_kms_key.main.arn]
  }
}

resource "aws_iam_role_policy" "report_worker" {
  role   = aws_iam_role.report_worker.id
  policy = data.aws_iam_policy_document.report_worker.json
}
