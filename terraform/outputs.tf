output "alb_dns_name" {
  value = aws_lb.internal.dns_name
}

output "ecr_repository_url" {
  value = aws_ecr_repository.app.repository_url
}

output "redshift_workgroup" {
  value = aws_redshiftserverless_workgroup.main.workgroup_name
}

output "aurora_endpoint" {
  value = aws_rds_cluster.state.endpoint
}

output "executor_task_role_arn" {
  value = aws_iam_role.executor_task.arn
}

output "query_role_arn" {
  value = aws_iam_role.query.arn
}
