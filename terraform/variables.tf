variable "region" {
  description = "Primary AWS Region (subject to compliance approval)"
  type        = string
  default     = "us-east-1"
}

variable "environment" {
  description = "dev | test | staging | prod (separate accounts for prod and non-prod)"
  type        = string
  default     = "dev"
}

variable "vpc_cidr" {
  type    = string
  default = "10.40.0.0/16"
}

variable "container_image" {
  description = "Immutable ECR image URI with digest"
  type        = string
  default     = "public.ecr.aws/docker/library/python:3.12-slim"
}

variable "certificate_arn" {
  description = "ACM certificate for the internal HTTPS listener"
  type        = string
  default     = ""
}

variable "allowed_model_arns" {
  description = "Approved Bedrock foundation-model or in-Region/geographic inference-profile ARNs. No global profiles."
  type        = list(string)
  default     = []
}

variable "redshift_base_rpu" {
  type    = number
  default = 8
}

variable "redshift_max_rpu" {
  type    = number
  default = 64
}

variable "redshift_monthly_rpu_hours_limit" {
  description = "Serverless usage limit; emits a metric when reached"
  type        = number
  default     = 2500
}

variable "idp_url" {
  description = "Token issuer used for user tokens (enterprise IdP / IAM Identity Center trusted token issuer)"
  type        = string
  default     = "https://idp.bank.example"
}
