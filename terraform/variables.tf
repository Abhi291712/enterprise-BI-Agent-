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

# ---------------------------------------------------------------- trusted identity propagation (v1.2.2)
variable "identity_center_instance_arn" {
  description = "IAM Identity Center instance ARN required in the query role trust policy"
  type        = string
  validation {
    condition     = can(regex("^arn:aws:sso:::instance/ssoins-[0-9a-f]+$", var.identity_center_instance_arn))
    error_message = "Must be an IAM Identity Center instance ARN."
  }
}

variable "identity_center_application_arn" {
  description = "Identity Center customer-managed application ARN for the BI agent (trusted token issuer app)"
  type        = string
  validation {
    condition     = can(regex("^arn:aws:sso::[0-9]{12}:application/ssoins-[0-9a-f]+/apl-[0-9a-f]+$", var.identity_center_application_arn))
    error_message = "Must be an Identity Center application ARN."
  }
}

variable "identity_store_arn" {
  description = "Identity store ARN whose users may be propagated to Redshift"
  type        = string
  validation {
    condition     = can(regex("^arn:aws:identitystore::[0-9]{12}:identitystore/d-[0-9a-f]+$", var.identity_store_arn))
    error_message = "Must be an identity store ARN."
  }
}

# ---------------------------------------------------------------- retention (v1.2.3)
variable "result_artifact_retention_days" {
  description = "Days before stored query result artifacts (results/) expire"
  type        = number
  default     = 30
}

variable "report_retention_days" {
  description = "Records-retention period for approved reports (reports/); set by the bank's records policy"
  type        = number
  default     = 2555 # ~7 years: illustrative, confirm with records management and legal
}
