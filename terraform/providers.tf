terraform {
  required_version = ">= 1.6"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.70"
    }
  }
  # backend "s3" {} # configured per account: separate prod and non-prod state
}

provider "aws" {
  region = var.region
  default_tags {
    tags = {
      project     = "enterprise-bi-agent"
      environment = var.environment
      data_class  = "internal-financial"
    }
  }
}

data "aws_availability_zones" "available" {
  state = "available"
}

data "aws_caller_identity" "current" {}
