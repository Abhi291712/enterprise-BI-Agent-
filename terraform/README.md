# Terraform — AWS reference deployment (not applied)

Private-only VPC with interface endpoints (Bedrock runtime, Redshift Data API, STS, KMS, ECR, logs, SQS),
Redshift Serverless with an RPU ceiling, usage limit and 30-second statement cap, Aurora PostgreSQL
Serverless v2 for metadata/pgvector, checkpoints, conversations and the execution ledger, encrypted S3
artifacts with a 30-day TTL on result objects, ECS Fargate behind an internal ALB with deployment circuit
breaker, and three IAM roles:

- `execution` — pulls images and writes logs;
- `agent` — Bedrock inference on an explicit allowlist of approved model / inference-profile ARNs only;
  no warehouse access;
- `executor` — assumed with an identity-enhanced session (`sts:SetContext`) to call the Redshift Data API,
  so RLS, masking and grants apply to the real user.

Not included here (account-level or org-specific): IAM Identity Center trusted token issuer and the
Redshift Identity Center application, CloudFront + WAF at the edge, SCPs that block global inference
profiles, ElastiCache for Valkey, backup vault and DR Region. `terraform validate` runs in CI; nothing
has been applied to an AWS account.
