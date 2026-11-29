# Technical appendices — status and where the code lives

The master architecture (`docs/architecture.md`) is frozen at v1.2. Each appendix records the
component-level engineering decisions. "Implemented" means a working local implementation with
tests; AWS-specific production pieces are noted separately.

| Appendix | Topic | Local implementation | Production gap |
| --- | --- | --- | --- |
| A | Database architecture, CDC and ETL | `warehouse/seed.py` — synthetic marts, immutable versioned snapshot schemas, atomic publish | DMS/Glue/dbt pipelines, GL reconciliation jobs |
| B | Metadata ingestion, embeddings, schema RAG | `retrieval/schema_rag.py` — entity-aware docs, auth filter before search, BM25 + dense hybrid, join expansion | Titan V2 embeddings, pgvector, reranker, recall evaluation |
| C | Multi-turn conversation and memory | `conversation/` — typed proposals, deterministic merge, clarification, topic switch, undo, versioned turns, idempotency | Aurora tables, summaries, long conversations |
| D | MetricFlow and semantic layer | `semantic/registry.py`, `semantic/compiler.py` — certified metrics, version pinning, semi-additive ratios | Self-hosted MetricFlow adapter over the dbt project |
| E | Text-to-SQL generation, validation, repair | `sqlsafety/validator.py`, exploratory node — positive allowlist, ≤2 repairs, forbidden vs repairable | Bedrock prompts tuned on the golden set, Redshift dialect tests |
| F | Security, identity, statistical privacy | `identity/`, `executor_service/` (token checks, entitlements, authz, atomic differencing), RLS views in `executor.py`, `privacy/disclosure.py`, `audit.py` | IAM Identity Center TIP, Redshift RLS/masking policies, SigV4/mTLS, Guardrails |
| G | LangGraph orchestration and reliability | `orchestration/workflow.py`, `orchestration/events.py`, `executor.py` ledger | Durable Postgres checkpointer, SQS workers, circuit breakers |
| H | Analytics, visualization, reporting | `analytics/insight.py`, `reports.py` — Decimal decomposition, chart rules, number verification, two-person approval | PDF rendering, QuickSight integration |
| I | Evaluation, feedback, LLMOps | `evaluation/harness.py`, `evaluation/golden/`, `feedback/loop.py` | 1,600-case set, Bedrock model comparison, prompt registry |
| J | Caching, latency, scalability, cost | `cache.py`, per-answer cost evidence | Valkey, load tests, per-user budgets |
| K | AWS infrastructure, CI/CD, DR | `terraform/`, `.github/workflows/ci.yml`, `Dockerfile` | Applied infrastructure, DR drills |
| L | Production code and repository | this repository | — |
