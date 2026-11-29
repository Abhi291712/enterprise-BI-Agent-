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
  description = "FastAPI and workers"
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

resource "aws_security_group" "data" {
  name        = "bi-agent-data"
  description = "Aurora and Redshift; app tier only"
  vpc_id      = aws_vpc.main.id

  ingress {
    from_port       = 5432
    to_port         = 5439
    protocol        = "tcp"
    security_groups = [aws_security_group.app.id]
  }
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

# Agent role: model inference only. It has no warehouse access; SQL runs in the executor
# role below under the end user's propagated Identity Center identity.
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
    sid       = "Kms"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
    resources = [aws_kms_key.main.arn]
  }
}

resource "aws_iam_role_policy" "agent" {
  role   = aws_iam_role.agent.id
  policy = data.aws_iam_policy_document.agent.json
}

# Executor role: assumed with an identity-enhanced session (sts:SetContext) so Redshift
# applies RLS, masking and grants to the real user.
resource "aws_iam_role" "executor" {
  name = "bi-agent-${var.environment}-executor"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { AWS = aws_iam_role.agent.arn }
      Action    = ["sts:AssumeRole", "sts:SetContext"]
    }]
  })
}

data "aws_iam_policy_document" "executor" {
  statement {
    sid = "DataApiOnWorkgroup"
    actions = [
      "redshift-data:ExecuteStatement", "redshift-data:DescribeStatement", "redshift-data:GetStatementResult",
      "redshift-data:CancelStatement",
    ]
    resources = [aws_redshiftserverless_workgroup.main.arn]
  }

  statement {
    sid       = "StatementsReadback"
    actions   = ["redshift-data:DescribeStatement", "redshift-data:GetStatementResult", "redshift-data:CancelStatement"]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "executor" {
  role   = aws_iam_role.executor.id
  policy = data.aws_iam_policy_document.executor.json
}
