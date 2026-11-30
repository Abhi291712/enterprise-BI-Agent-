resource "aws_s3_bucket" "artifacts" {
  bucket_prefix = "bi-agent-${var.environment}-artifacts-"
}

resource "aws_s3_bucket_public_access_block" "artifacts" {
  bucket                  = aws_s3_bucket.artifacts.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "artifacts" {
  bucket = aws_s3_bucket.artifacts.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm     = "aws:kms"
      kms_master_key_id = aws_kms_key.main.arn
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "artifacts" {
  bucket = aws_s3_bucket.artifacts.id
  rule {
    id     = "result-artifact-ttl"
    status = "Enabled"
    filter {
      prefix = "results/"
    }
    expiration {
      days = var.result_artifact_retention_days
    }
  }

  # Approved reports are business records: kept for the records-retention period, then expired.
  rule {
    id     = "report-record-retention"
    status = "Enabled"
    filter {
      prefix = "reports/"
    }
    expiration {
      days = var.report_retention_days
    }
    noncurrent_version_expiration {
      noncurrent_days = 30
    }
  }
}

# Warehouse: Redshift Serverless with capacity ceiling and usage limit.
resource "aws_redshiftserverless_namespace" "main" {
  namespace_name        = "bi-agent-${var.environment}"
  db_name               = "analytics"
  kms_key_id            = aws_kms_key.main.arn
  manage_admin_password = true
}

resource "aws_redshiftserverless_workgroup" "main" {
  namespace_name       = aws_redshiftserverless_namespace.main.namespace_name
  workgroup_name       = "bi-agent-${var.environment}"
  base_capacity        = var.redshift_base_rpu
  max_capacity         = var.redshift_max_rpu
  publicly_accessible  = false
  enhanced_vpc_routing = true
  subnet_ids           = aws_subnet.private[*].id
  security_group_ids   = [aws_security_group.redshift.id]

  config_parameter {
    parameter_key   = "max_query_execution_time"
    parameter_value = "30"
  }
}

resource "aws_redshiftserverless_usage_limit" "compute" {
  resource_arn  = aws_redshiftserverless_workgroup.main.arn
  usage_type    = "serverless-compute"
  amount        = var.redshift_monthly_rpu_hours_limit
  period        = "monthly"
  breach_action = "emit-metric"
}

# Aurora PostgreSQL: metadata + pgvector, LangGraph checkpoints, conversations, execution ledger.
resource "aws_db_subnet_group" "main" {
  name       = "bi-agent-${var.environment}"
  subnet_ids = aws_subnet.private[*].id
}

resource "aws_rds_cluster" "state" {
  cluster_identifier                  = "bi-agent-${var.environment}"
  engine                              = "aurora-postgresql"
  engine_mode                         = "provisioned"
  engine_version                      = "16.4"
  database_name                       = "bi_agent"
  master_username                     = "bi_admin"
  manage_master_user_password         = true
  storage_encrypted                   = true
  kms_key_id                          = aws_kms_key.main.arn
  db_subnet_group_name                = aws_db_subnet_group.main.name
  vpc_security_group_ids              = [aws_security_group.aurora.id]
  iam_database_authentication_enabled = true
  backup_retention_period             = 14
  deletion_protection                 = var.environment == "prod"
  skip_final_snapshot                 = var.environment != "prod"
  final_snapshot_identifier           = "bi-agent-${var.environment}-final"

  serverlessv2_scaling_configuration {
    min_capacity = 0.5
    max_capacity = 8
  }
}

resource "aws_rds_cluster_instance" "state" {
  count              = 2
  identifier         = "bi-agent-${var.environment}-${count.index}"
  cluster_identifier = aws_rds_cluster.state.id
  instance_class     = "db.serverless"
  engine             = aws_rds_cluster.state.engine
  engine_version     = aws_rds_cluster.state.engine_version
}

resource "aws_sqs_queue" "reports" {
  name                       = "bi-agent-${var.environment}-reports"
  kms_master_key_id          = aws_kms_key.main.arn
  visibility_timeout_seconds = 300
}

# v1.2.2: TLS-only access and no access for principals outside this deployment's task roles.
data "aws_iam_policy_document" "artifacts_bucket" {
  statement {
    sid     = "DenyInsecureTransport"
    effect  = "Deny"
    actions = ["s3:*"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    resources = [aws_s3_bucket.artifacts.arn, "${aws_s3_bucket.artifacts.arn}/*"]
    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }

  statement {
    sid     = "DenyObjectAccessOutsideTaskRoles"
    effect  = "Deny"
    actions = ["s3:GetObject", "s3:PutObject"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    resources = ["${aws_s3_bucket.artifacts.arn}/*"]
    condition {
      test     = "StringNotEquals"
      variable = "aws:PrincipalArn"
      values   = [aws_iam_role.agent.arn, aws_iam_role.report_worker.arn]
    }
  }
}

resource "aws_s3_bucket_policy" "artifacts" {
  bucket     = aws_s3_bucket.artifacts.id
  policy     = data.aws_iam_policy_document.artifacts_bucket.json
  depends_on = [aws_s3_bucket_public_access_block.artifacts]
}
