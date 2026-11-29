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
    resources = [aws_secretsmanager_secret.executor_service.arn]
  }

  statement {
    actions   = ["kms:Decrypt"]
    resources = [aws_kms_key.main.arn]
  }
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

  statement {
    sid       = "Artifacts"
    actions   = ["s3:GetObject", "s3:PutObject"]
    resources = ["${aws_s3_bucket.artifacts.arn}/*"]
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
data "aws_iam_policy_document" "query_trust" {
  statement {
    actions = ["sts:AssumeRole", "sts:SetContext"]
    principals {
      type        = "AWS"
      identifiers = [aws_iam_role.executor_task.arn]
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
    sid       = "ResultsInReportsOut"
    actions   = ["s3:GetObject", "s3:PutObject"]
    resources = ["${aws_s3_bucket.artifacts.arn}/results/*", "${aws_s3_bucket.artifacts.arn}/reports/*"]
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
