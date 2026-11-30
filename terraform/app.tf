resource "aws_ecr_repository" "app" {
  name                 = "enterprise-bi-agent"
  image_tag_mutability = "IMMUTABLE"

  image_scanning_configuration {
    scan_on_push = true
  }

  encryption_configuration {
    encryption_type = "KMS"
    kms_key         = aws_kms_key.main.arn
  }
}

resource "aws_cloudwatch_log_group" "app" {
  name              = "/bi-agent/${var.environment}/app"
  retention_in_days = 90
  kms_key_id        = aws_kms_key.main.arn
}

resource "aws_ecs_cluster" "main" {
  name = "bi-agent-${var.environment}"

  setting {
    name  = "containerInsights"
    value = "enabled"
  }
}

resource "aws_ecs_task_definition" "api" {
  family                   = "bi-agent-api"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = "1024"
  memory                   = "2048"
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.agent.arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }

  container_definitions = jsonencode([{
    name         = "api"
    image        = var.container_image
    essential    = true
    portMappings = [{ containerPort = 8000, protocol = "tcp" }]
    readonlyRootFilesystem = true
    environment = [
      { name = "BI_AGENT_ENV", value = "production" },
      { name = "BI_AGENT_LLM", value = "bedrock" },
      { name = "BI_AGENT_BEDROCK_REGION", value = var.region },
      { name = "BI_AGENT_EXECUTOR_URL", value = "http://executor.${aws_service_discovery_private_dns_namespace.internal.name}:8100" },
      { name = "BI_AGENT_IDP_URL", value = var.idp_url },
    ]
    secrets = [
      { name = "BI_AGENT_EXECUTOR_SERVICE_SECRET", valueFrom = aws_secretsmanager_secret.executor_service.arn },
      { name = "BI_AGENT_API_CLIENT_SECRET", valueFrom = aws_secretsmanager_secret.api_client.arn },
    ]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.app.name
        awslogs-region        = var.region
        awslogs-stream-prefix = "api"
      }
    }
  }])
}

resource "aws_lb" "internal" {
  name               = "bi-agent-${var.environment}"
  internal           = true
  load_balancer_type = "application"
  subnets            = aws_subnet.private[*].id
  security_groups    = [aws_security_group.alb.id]
  drop_invalid_header_fields = true
}

resource "aws_lb_target_group" "api" {
  name        = "bi-agent-${var.environment}-api"
  port        = 8000
  protocol    = "HTTP"
  target_type = "ip"
  vpc_id      = aws_vpc.main.id

  health_check {
    path    = "/health"
    matcher = "200"
  }
}

resource "aws_lb_listener" "https" {
  count             = var.certificate_arn == "" ? 0 : 1
  load_balancer_arn = aws_lb.internal.arn
  port              = 443
  protocol          = "HTTPS"
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-2021-06"
  certificate_arn   = var.certificate_arn

  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.api.arn
  }
}

resource "aws_ecs_service" "api" {
  name            = "bi-agent-api"
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.api.arn
  desired_count   = 2
  launch_type     = "FARGATE"

  network_configuration {
    subnets          = aws_subnet.private[*].id
    security_groups  = [aws_security_group.app.id]
    assign_public_ip = false
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.api.arn
    container_name   = "api"
    container_port   = 8000
  }

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }
}

# ---------------------------------------------------------------- executor service
# Separate task definition, task role and security group: the isolation boundary on
# Fargate is the TASK, so the executor never shares a task with the API.
resource "aws_service_discovery_private_dns_namespace" "internal" {
  name = "bi-agent.internal"
  vpc  = aws_vpc.main.id
}

resource "aws_service_discovery_service" "executor" {
  name = "executor"

  dns_config {
    namespace_id = aws_service_discovery_private_dns_namespace.internal.id
    dns_records {
      type = "A"
      ttl  = 10
    }
  }
}

resource "aws_cloudwatch_log_group" "executor" {
  name              = "/bi-agent/${var.environment}/executor"
  retention_in_days = 365
  kms_key_id        = aws_kms_key.main.arn
}

resource "aws_ecs_task_definition" "executor" {
  family                   = "bi-agent-executor"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = "1024"
  memory                   = "2048"
  execution_role_arn       = aws_iam_role.execution_executor.arn
  task_role_arn            = aws_iam_role.executor_task.arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }

  container_definitions = jsonencode([{
    name                   = "executor"
    image                  = var.container_image
    essential              = true
    command                = ["uvicorn", "bi_agent.executor_service.main:app", "--host", "0.0.0.0", "--port", "8100"]
    portMappings           = [{ containerPort = 8100, protocol = "tcp" }]
    readonlyRootFilesystem = true
    environment = [
      { name = "BI_AGENT_ENV", value = "production" },
      { name = "BI_AGENT_IDP_URL", value = var.idp_url },
      { name = "BI_AGENT_QUERY_ROLE_ARN", value = aws_iam_role.query.arn },
      { name = "BI_AGENT_WORKGROUP", value = aws_redshiftserverless_workgroup.main.workgroup_name },
    ]
    secrets = [
      { name = "BI_AGENT_EXECUTOR_SERVICE_SECRET", valueFrom = aws_secretsmanager_secret.executor_service.arn },
      { name = "BI_AGENT_SECURITY_STORE", valueFrom = aws_secretsmanager_secret.security_store.arn },
    ]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.executor.name
        awslogs-region        = var.region
        awslogs-stream-prefix = "executor"
      }
    }
  }])
}

resource "aws_ecs_service" "executor" {
  name            = "bi-agent-executor"
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.executor.arn
  desired_count   = 2
  launch_type     = "FARGATE"

  network_configuration {
    subnets          = aws_subnet.private[*].id
    security_groups  = [aws_security_group.executor.id]
    assign_public_ip = false
  }

  service_registries {
    registry_arn = aws_service_discovery_service.executor.arn
  }

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }
}

# ---------------------------------------------------------------- report worker
resource "aws_ecs_task_definition" "report_worker" {
  family                   = "bi-agent-report-worker"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = "512"
  memory                   = "1024"
  execution_role_arn       = aws_iam_role.execution_worker.arn
  task_role_arn            = aws_iam_role.report_worker.arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }

  container_definitions = jsonencode([{
    name                   = "worker"
    image                  = var.container_image
    essential              = true
    command                = ["python", "-m", "bi_agent.report_worker"]
    readonlyRootFilesystem = true
    environment = [
      { name = "BI_AGENT_REPORT_QUEUE_URL", value = aws_sqs_queue.reports.url },
      { name = "BI_AGENT_ARTIFACT_BUCKET", value = aws_s3_bucket.artifacts.bucket },
    ]
  }])
}

resource "aws_ecs_service" "report_worker" {
  name            = "bi-agent-report-worker"
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.report_worker.arn
  desired_count   = 1
  launch_type     = "FARGATE"

  network_configuration {
    subnets          = aws_subnet.private[*].id
    security_groups  = [aws_security_group.worker.id]
    assign_public_ip = false
  }
}
