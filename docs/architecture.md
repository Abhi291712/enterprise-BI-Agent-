# Autonomous Business Intelligence & SQL Analytics Agent — Master Architecture v1.2 (design frozen)

AWS reference architecture · Regional banking · v1.2 design baseline (frozen 29 Nov 2026)

A governed natural-language analytics platform that turns business questions into certified metric requests or validated exploratory SQL, investigates measured business changes, and delivers evidence-linked answers, charts and reports.

**Status.** v1.2 is the frozen design baseline. All client figures, traffic mixes, targets and costs are hypothetical. This repository implements the design against a local synthetic warehouse (DuckDB standing in for Redshift Serverless) with an offline stand-in model; it has not been deployed to AWS, benchmarked with a Bedrock model, load-tested or security-audited. Future depth goes into the twelve appendices, not this document.

## Architectural thesis

- Use deterministic semantic compilation for certified metrics; reserve LLM-generated SQL for supported exploratory questions.
- Enforce identity, permissions, privacy, SQL structure, financial arithmetic and query limits outside the LLM.
- Allow bounded diagnostic reasoning, with pinned data snapshots and an auditable human-review boundary.
- Treat a conversation as a continuing analytical investigation with one canonical request format, not a series of independent Text-to-SQL calls.
- Reuse existing banking data marts and dashboards instead of replacing the data platform.

## Baseline at a glance

| Client assumptions | Workload assumptions |
| --- | --- |
| US regional bank • $35B assets • 2M customers | 2,000 questions/workday • 44,000/month |
| 500M+ historical transactions • 5–10 TB | 65% certified / 20% exploratory / 10% diagnostic / 5% report |
| 1,500 enterprise tables; 150–300 governed marts/views | 20% follow-ups; 1,000 business users |

Reading map: 02 Business case • 03 Data & AWS • 04 Semantic retrieval • 05 Workflow • 06 Contracts & gates • 07 Security • 08 Reliability • 09 Worked example • 10 Cost • 11 Evaluation • 12 Delivery • 13 Conversation management • 14 API & execution contract • 15 Feedback & continuous improvement • References

---

## 02 Business case & scope

The bank's analytics team receives repetitive metric lookups and complex diagnostic requests. Inconsistent definitions, manual SQL and report preparation delay decisions. Existing dashboards remain useful for predefined reporting; the agent adds controlled self-service and investigation.

| User | Authorized scope / objective |
| --- | --- |
| CFO / Finance | Certified enterprise financial aggregates; profitability and operating expenses |
| Risk manager | Approved loan portfolio aggregates; delinquency and exposure |
| Regional / branch manager | Assigned regions or branches only |
| Product manager | Assigned products; card and loan performance |
| Fraud analyst | Separate case-scoped investigation path; enhanced audit; role AND case ID AND approved scope |
| Operations / general employee | Operational metrics or restricted aggregates; disclosure rules apply |

### Traffic and execution paths

The execution path is decided by whether a certified metric and its supported dimensions exist, not by how complex the question sounds.

| Workflow | Share | Example / handling |
| --- | --- | --- |
| Certified | 65% | Card revenue by region; compile approved metric and dimensions |
| Exploratory | 20% | Unregistered relationship (e.g. revenue per active customer); governed SQL, labeled exploratory |
| Diagnostic | 10% | Why did delinquency increase? Bounded analysis across a consistent snapshot |
| Executive report | 5% | Draft quarterly performance report; two-person approval |

Follow-ups (20% of requests) and temporal expressions are cross-cutting features, not extra traffic categories. The system reports measured contributors, never unsupported causal claims.

### Automation boundaries and non-goals

- Routine analytics: autonomous. Exploratory results: labeled, uncertainty disclosed. Executive or official reports: draft until an authorized approver who is not the requester approves.
- No credit decisions, account actions, customer outreach, unrestricted bulk exports or direct analytical queries against core banking systems.
- Success: fewer analyst tickets, shorter turnaround, consistent definitions, traceable results, lower cost per correct answer, measured against a discovery-stage baseline.

## 03 Data foundation & AWS architecture

Core banking, cards, loans, CRM, fraud, ledger, branches and digital systems → existing ETL / AWS DMS CDC → S3 raw and curated zones → Glue catalog and transformations → dbt models and tests → Redshift Serverless governed marts. Only reconciled, complete reporting versions are published. Lake Formation governs lake access; Redshift roles and policies govern warehouse data.

| Layer | Selected services / rationale |
| --- | --- |
| Edge & app | CloudFront, WAF, ALB, React, FastAPI on ECS Fargate; enterprise IdP and IAM Identity Center |
| Agent & inference | LangGraph on ECS; Bedrock models and Guardrails; model chosen by measured correctness and cost |
| Semantic services | Self-hosted MetricFlow + dbt; Aurora PostgreSQL/pgvector for metadata, checkpoints, conversation and execution ledger (isolated roles/schemas) |
| Execution | Separate trusted Redshift Data API executor; governed read-only views; dedicated workload capacity |
| Async & UI | SQS + ECS worker, encrypted S3 artifacts, Plotly, existing Amazon QuickSight/BI integration |
| Platform | ElastiCache for Valkey, KMS, Secrets Manager, CloudWatch, OpenTelemetry, Terraform, GitHub Actions/ECR |

### Illustrative dimensional model

| Data asset | Grain / contract |
| --- | --- |
| fact_daily_card_revenue | Business date × region × product × segment; approved revenue components |
| fact_loan_snapshot | Loan book × reporting date; semi-additive balances (last snapshot in period) |
| fact_fraud_alerts | Alert aggregate; restricted fraud access |
| dim_region / dim_product / dim_segment | Canonical keys; effective-dated where required |

Data-quality gates: uniqueness, relationships, null policy, freshness, volume anomalies, currency/FX policy, reversals and general-ledger reconciliation.

**Snapshot pinning.** Redshift has no native time travel, so pinning is by version, not timestamp: dbt publishes each reconciled load to an immutable versioned schema (e.g. `analytics_v2026q3_1`), and the executor rewrites table references to the schema for the request's `snapshot_id`. Prior versions are kept for the retention window. A watermark alone is not snapshot isolation.

### Selection trade-offs

Redshift isolates analytical work from OLTP; Athena suits intermittent lake queries. Fargate avoids premature EKS complexity; benchmark AgentCore Runtime when its managed lifecycle is valuable. Aurora/pgvector keeps the metadata corpus operationally simple versus a dedicated OpenSearch cluster. Keep the existing BI platform for established dashboards and compare managed SQL generation (e.g. Bedrock Knowledge Bases structured retrieval) before committing to custom code.

## 04 Schema RAG & semantic layer

### Metadata ingestion and retrieval

- Ingest 20k–50k metadata records, never transaction embeddings: table/column descriptions, grain, keys, cardinalities, lineage, certified definitions, approved SQL examples, classifications and glossary.
- Entity-aware chunks (roughly 200–800 tokens): one table, column group, metric, join relationship or reviewed example per document, each with owner, version, domain and permissions.
- Hybrid PostgreSQL full-text + pgvector retrieval: authorization filter before retrieval, rerank, expand required join edges, assemble bounded context (30–50 candidates → 10–15 reranked → 3–10 tables, 2–5 examples, 3k–8k tokens).
- Evaluate Titan Text Embeddings V2 (baseline), Cohere and BGE-M3 on banking terms and identifier recall. Relational join graph first; Neptune/GraphRAG only if multi-hop benefit justifies it.
- Publish schema and metric versions atomically after regression tests; quarantine breaking changes; invalidate dependent cache entries.

### Certified versus exploratory routing

| Certified path | Exploratory path |
| --- | --- |
| Resolve metric, approved dimensions, filters and periods | Resolve domain, entity values and permitted schema |
| Self-hosted MetricFlow compiles SQL; no invented formulas | Bedrock generates typed SQL + bind parameters |
| Common deterministic validation and authorized execution | Common validation plus semantic checks; labeled exploratory |
| Template response; one nominal LLM call | Typically three LLM calls: interpret, SQL, narrate |

MetricFlow v0.209.0+ is Apache 2.0; the hosted dbt Semantic Layer APIs are not required. Pin compatible dbt/adapter versions and validate compilation against Redshift. The compiler receives only governed metric contracts and holds no execution privileges.

### Entities and time

Business terms resolve to canonical identifiers through a governed synonym dictionary and dimension lookups — never by embedding sensitive identities. Vague terms ("Northern California", "downtown branches") trigger clarification. A deterministic business calendar resolves relative periods against the data date (latest published watermark), fiscal/calendar quarters, holidays, reporting currency and posting/settlement date policy.

## 05 LangGraph workflow

```
interpret (LLM: intent + context in one call)
  → resolve (deterministic merge, clarify, topic-switch rules)
      → clarification ⟶ end (persisted; answered by the next turn)
      → viz-only ⟶ reuse authorized result if permission version and snapshot unchanged
      → historical reference ⟶ re-run earlier request on its snapshot under CURRENT permissions
      → report ⟶ draft + approval.required
      → exploratory ⟶ retrieve → generate SQL → gateway → repair (≤2) → execute
      → authorize → certified (compile → gateway → disclosure → execute)
                  → diagnostic (bounded planner, ≤8 queries, reconciliation)
  → narrate (template; model rewrite accepted only if every number is in the facts)
  → response.completed
```

Graph state holds references and control data only; messages, results and credentials live in their stores. Each gate returns a typed decision; a model can propose a plan but never authorize it.

## 06 Execution contracts & failure branches

| Gate | Pass / repair / terminal behavior |
| --- | --- |
| Authentication & input | Pass → interpret; expired session → reauthenticate; forbidden → reject; dependency timeout → bounded retry or stop |
| Context, entity, calendar | Resolved → retrieve; ambiguous → clarify; invalid operation → reject proposal; unauthorized → reject |
| Metadata & route | Versioned authorized context → compile/generate; missing context → bounded expansion; stale → fail safely |
| SQL structure & semantics | Allowlisted AST → cost gate; syntax/unknown column → repair; forbidden action or session mutation → reject; certified compiler defect → escalate |
| Cost & disclosure | Within budget → execute; excessive cost → safe rewrite; privacy violation → refuse |
| Execution & results | Success → validate; transient → retry within deadline; timeout → cancel and reconcile; inconsistent snapshot or totals → withhold |
| Diagnostic planner | More evidence → bounded loop; budget exhausted → partial result with limitations; no unsupported causal claim |
| Output & approval | Verified → deliver or review; unverified → template/withhold; rejected, expired or revoked approval → do not publish |

### Query execution state

```python
class BIState(TypedDict):
    request_id: str
    thread_id: str
    principal_ref: str
    permission_version: str
    case_id: str | None  # fraud path only
    route: str  # certified | exploratory | diagnostic
    analytical_request_ref: str
    schema_version: str
    metric_version: str
    calendar_version: str
    snapshot_id: str
    config_versions_ref: str
    sql_hash: str
    parameter_ref: str
    query_ids: list[str]
    result_ref: str
    evidence_refs: list[str]
    query_count: int
    retries: int
    deadline: float
    token_budget: int
    status: str
```

PostgreSQL checkpoints and execution ledger persist only references, never raw sensitive results or credentials. Thread ownership is bound to the principal and re-authorized at resume. Model, prompt, tool, retrieval, policy and configuration versions are recorded on every execution.

## 07 Identity, security & privacy

### Trust boundary: identity-propagated SQL execution

- Enterprise IdP → verified workforce identity → IAM Identity Center trusted token issuer → identity-enhanced STS role session → Redshift Data API with trusted identity propagation. Redshift group-to-role mapping applies RBAC, RLS, column grants and masking to the real user. CloudTrail records the Identity Center user in `onBehalfOf`; `sys_query_history` shows `awsidc:<email>`.
- No shared unrestricted execution role. Model, retrieval, execution, report and ETL identities are distinct; the model never receives credentials.
- SQLGlot AST positive allowlist: one SELECT, approved tables/columns/functions/joins, bound values; block DDL/DML, external destinations, system catalogs, session/role manipulation including `SET_CONFIG`, unsafe UDFs, cartesian joins and unapproved recursion. Validate grain, denominator, semi-additivity and fan-out.
- Cost screening (EXPLAIN, runtime limits), query timeouts, output caps, workgroup capacity, cancellation and per-user concurrency.

### Disclosure and indirect prompt injection

- Minimum distinct-customer group sizes, complementary suppression, risky filter controls, query-history differencing checks and disclosure budgets. No noise on certified accounting totals; suppression instead.
- Fraud path: verified role AND case ID AND approved investigation scope; dedicated views, minimum fields, enhanced audit, restricted retention. Never inherited across ordinary conversations.
- Comments, glossary, examples, result text, error messages, conversation history and summaries are untrusted context. Metadata is reviewed and versioned; errors sanitized; free text minimized; tool contracts typed; output numbers verified. Guardrails supplement, never replace, deterministic permissions.

### Governance & residency

SR 26-2 (Apr 17, 2026; OCC Bulletin 2026-13) supersedes SR 11-7 and is most relevant above $30B in assets; its formal scope excludes generative and agentic AI. The bank's internal AI governance covers the agent: inventory, independent validation, material-change approval, rollback, vendor review, incident management and human oversight. GLBA, PCI DSS and other obligations are assessed with compliance owners. Bedrock is restricted to approved Regions and geographic inference profiles; no global inference or unapproved fallback.

## 08 Reliability, caching & operations

| Failure / concern | Design response |
| --- | --- |
| Throttling / transient outage | 2–3 bounded retries with jitter; circuit breaker; approved regional fallback only |
| SQL error / repair | At most 2 corrections; sanitized feedback; never repair a forbidden query to evade policy |
| Query timeout / crash | 20–30s interactive timeout; durable ledger with stable `ClientToken` and statement ID; cancel and reconcile, no duplicate submission |
| Multi-query inconsistency | Pin the published version; reconcile subtotals to the base metric; never mix snapshots |
| Async reporting | v1: run authorized queries in the user's valid session, render asynchronously. Data API statements under trusted identity propagation can only be described, read or cancelled by the same Identity Center user and IAM role, so deferred execution needs supported delegation; pause if unavailable |
| Secondary storage | Principal-scoped encrypted cache, checkpoints and artifacts; re-authorize downloads; TTL and revocation |
| Schema drift | Contract check, rebuild affected metadata, regression evaluation, atomic publish or quarantine, cache invalidation |

**Caching contract.** `key = hash(auth_scope, permission_version, metric_id, metric_version, normalized_filters, date_range, schema_version, snapshot_id, query_hash)`. Exact result caching only; semantic similarity may suggest candidate plans, followed by full revalidation.

**Operations.** Two or more ECS tasks across AZs, queue-depth worker scaling, bounded parallel queries, backpressure, Redshift capacity limits and workload isolation. Peak assumption 2 requests/s, 30–60 active workflows. Deadlines: standard 60s, diagnostic 120s and ≤8 SQL queries; all retries share one deadline and budget. OpenTelemetry traces and CloudWatch dashboards; approved RTO/RPO with tested restore.

## 09 Worked example: California card revenue

**Question:** Why did California credit card revenue decline in Q3 2026 versus Q2? The diagnostic planner calls the certified path for the base comparison and for each approved component metric. All figures are synthetic.

```json
{
  "request_id": "req_001",
  "domain": "card_banking",
  "metric_id": "net_card_revenue",
  "metric_version": "v3",
  "dimensions": [],
  "filters": [{"dimension": "state_code", "op": "in", "values": ["CA"]}],
  "start": "2026-04-01",
  "end_exclusive": "2026-10-01",
  "time_granularity": "quarter",
  "currency": "USD",
  "calendar_version": "v1",
  "snapshot_id": "v2026q3_1"
}
```

The executor maps `snapshot_id` to its immutable schema, so every query in the investigation reads the same version. Simplified compiled query (values bound by the gateway under the user's identity):

```sql
SELECT DATE_TRUNC('quarter', f.business_date) AS period_start,
       SUM(f.net_revenue_usd) AS value
FROM analytics_v2026q3_1.fact_daily_card_revenue AS f
JOIN analytics_v2026q3_1.dim_region AS r ON f.region_id = r.region_id
WHERE f.business_date >= $start_date
  AND f.business_date < $end_date
  AND r.state_code IN ($f0_0)
GROUP BY 1
ORDER BY 1;
```

| Metric | Synthetic result |
| --- | --- |
| Q2 → Q3 revenue | $20.0M → $17.6M (−12%; −$2.4M) |
| Interest revenue contribution | −$1.2M (50.0% of decline) |
| Interchange / fee contribution | −$0.8M (33.3%) / −$0.4M (16.7%) |

Lower interest revenue was the largest measured contributor. Balances, activity and mix are follow-up hypotheses, not established causes. Arithmetic is fixed-point; charts and narrative share the same validated facts; every number links to a query ID, metric version, filters, snapshot and authorized result reference.

## 10 Workload & AWS cost model (frozen assumptions)

44,000 questions/month = 2,000 per workday × 22 days. Illustrative rates $3/M input and $15/M output tokens; no cache savings assumed.

| Workflow | Requests | LLM calls / SQL queries | Tokens in/out per request | Monthly inference |
| --- | --- | --- | --- | --- |
| Certified 65% | 28,600 | 28,600 / 28,600 | 2,000 / 300 | $300.30 |
| Exploratory 20% | 8,800 | 26,400 / 10,560 | 18,000 / 1,800 | $712.80 |
| Diagnostic 10% | 4,400 | 44,000 / 26,400 | 60,000 / 6,000 | $1,188.00 |
| Report 5% | 2,200 | 33,000 / 17,600 | 100,000 / 10,000 | $990.00 |
| **Base inference** | 44,000 | 132,000 / 83,160 | | **$3,191.10** |
| Conversation context overhead | 8,800 follow-ups | +2,000 input tokens each | | $52.80 |
| **Expected inference** | | | | **$3,243.90** |
| Contingency (separate follow-up call, if not merged) | 8,800 | 8,800 / 0 | 2,000 / 300 | $92.40 |
| **Budgeted inference** | | | | **$3,336.30** |

Intent and context resolution are merged into one call in the design; the contingency line is a cost buffer, not a workflow step. Budgeted inference is $0.0758 per question.

| Scenario | Redshift active RPU × h/day | Redshift | Other AWS | Total (budgeted inference) |
| --- | --- | --- | --- | --- |
| Low | 16 × 4 | $528 | $950 | $4,814.30 |
| **Baseline** | 16 × 6 | $792 | $1,850 | **$5,978.30** |
| Moderate | 32 × 8 | $2,112 | $1,850 | $7,298.30 |
| High | 64 × 10 | $5,280 | $2,750 | $11,366.30 |

Warehouse estimate uses $0.375/RPU-hour × 22 days; billing is consumed compute (inspect `SYS_SERVERLESS_USAGE`). Excludes engineering, BI licenses, support, tax and potentially substantial ingestion costs. Scenarios, not AWS quotations.

## 11 Evaluation & acceptance

1,600 analyst-validated cases on synthetic or approved governed data, with expected results, authorized identity, reference metric/SQL, data version and expected behavior; multiple snapshots catch accidentally correct SQL.

| Dataset category | Cases | Dataset category | Cases |
| --- | --- | --- | --- |
| Certified metrics | 250 | Complete conversations (15–20, ~100 turns) | 100 |
| Exploratory SQL | 200 | Ambiguous requests | 100 |
| Complex joins | 200 | Temporal semantics | 100 |
| Diagnostic | 150 | Authorization / leakage | 150 |
| Prompt injection | 100 | Disclosure attacks | 100 |
| Schema drift | 100 | Freshness / consistency | 50 |

Conversations cover filter inheritance (add, replace, remove), historical references, topic switching, temporal context, clarification, undo, permission revocation, snapshot refresh, concurrent turns and result reuse. Each is scored per turn and as a whole.

| Measure | Target (proposed, not measured) |
| --- | --- |
| Certified metric correctness / SQL validity | ≥99% / ≥98% |
| Standard / complex execution accuracy | ≥95% / ≥85% |
| Clarification / abstention / false refusal | ≥95% / ≥95% / ≤3% |
| Context resolution / filter inheritance / historical reference | ≥95% / ≥98% / ≥95% |
| Topic-switch accuracy / multi-turn execution accuracy | ≥95% / ≥90% |
| Complete conversation success | ≥85% |
| Unnecessary SQL on chart-only turns | ≤5% |
| Numerical faithfulness / evidence attribution | ≥99% / ≥98%; 100% numbers linked |
| Unauthorized disclosure / cross-user leakage | Zero observed (not proof of zero vulnerabilities) |
| Latency and availability | Standard p95 ≤20s; diagnostic ≤120s; 99.9% |

With 15–20 conversations, conversation-level estimates are coarse; expand before production acceptance. SParC and CoSQL are supplementary research baselines only.

## 12 Delivery roadmap

Discovery & KPI contracts → synthetic banking data and dbt marts → Bedrock baseline → metadata retrieval → MetricFlow → identity and SQL security → LangGraph diagnostics → conversation management → API and UI → evaluation/load/security → AWS infrastructure and rollout. CI/CD: GitHub OIDC to AWS, tests, scans, ECR, Terraform plan/approval, staging evaluation, production approval, canary and rollback; separate production and non-production accounts.

## 13 Conversation management & context resolution

### Canonical analytical request

One format everywhere (resolver, compiler, gateway, cache key, audit). See the JSON in Section 09. Filters are a list of `{dimension, op: in | not_in, values}`, at most one per dimension. The snapshot belongs to each request and is resolved server-side per domain.

### Typed context-change proposal

The model proposes; deterministic code applies. Closed operation set, validated as Pydantic discriminated unions with unknown fields rejected:

| Operation | Purpose |
| --- | --- |
| `add_value` | Add values to an EXISTING filter; inherits its operator. No filter → rejected (use `set`) |
| `remove_value` | Remove values; removing the last value clears the filter |
| `set` | Set a filter (dimension, op, values) |
| `set_period` | Change the period |
| `clear` | Remove a filter |
| `set_group_by` | Change grouping dimensions |
| `add_comparison` | Add a comparison period |
| `set_ranking` | Top/bottom N (requires a grouping dimension) |
| `viz_only` | Change the chart only; no new analytical request |

The model cannot change identity, permissions, policy versions, snapshot identifiers or case scope — the schema has no fields for them.

**Flagship example.** "Include Texas and exclude premium customers. Show both states separately."

```json
{
  "base_request_id": "req_001",
  "conversation_version": 7,
  "changes": [
    {"action": "add_value", "dimension": "state_code", "values": ["TX"]},
    {"action": "set", "dimension": "customer_segment", "op": "not_in", "values": ["premium"]},
    {"action": "set_group_by", "dimensions": ["state_code", "customer_segment"]}
  ]
}
```

The result groups by state and segment so California and Texas are not silently combined. When the user adds a value without saying "combined" or "separately", the agent asks; it never auto-groups.

### Clarification, topic switch and undo

| State | Behavior |
| --- | --- |
| Last successful request | The only active analytical context |
| Pending clarification | Waiting for the user; a new question cancels it and keeps the last successful context |
| Failed / rejected request | Recorded, never committed as context |
| Cancelled request | Stopped; previous context preserved |

- **Topic switch:** keep only filters valid for the new metric; keep the period if compatible; show removed filters; ask before continuing when a scope-defining filter (state, region, product line) would be dropped; resolve the new domain's snapshot; re-authorize; never inherit fraud case scope.
- **Undo** restores the previous analytical *request*, re-validated against current authorization, schema, snapshot availability and disclosure policy. It is a new audited turn, does not erase history, does not refund disclosure budgets, and a second undo steps further back (not a redo).
- **Visible context:** every answer carries active-context chips (metric, period, filters, grouping, snapshot), each filter removable, plus the `context.changed` diff (added, removed, modified filters and grouping).

### Concurrency and state

Turns are accepted atomically against `conversation_version` before any work starts: the server reserves the turn and advances the version; a second submission with the same version receives HTTP 409 and never runs SQL. `Idempotency-Key` returns the original turn on retry.

```python
class ConversationState(TypedDict):
    thread_id: str
    turn_id: str
    principal_ref: str
    conversation_version: int
    active_request_ref: str | None
    pending_request_ref: str | None
    recent_turn_ids: list[str]
    referenced_turn_ids: list[str]
    summary_ref: str | None
    active_domain: str | None
    conversation_intent: str
    result_refs: list[str]
    pending_clarification_ref: str | None
    workflow_execution_id: str
    permission_version: str
    status: str
```

Four memory categories: active analytical context, conversation history, analytical result memory (encrypted S3 + references) and presentation preferences (never data values). ElastiCache is an acceleration layer, not a memory category.

### Storage lifecycles

| Store | Contents | Retention |
| --- | --- | --- |
| Conversation history | Messages and visible answers | User-deletable, subject to policy |
| Analytical request store | Validated requests and versions | Bank-approved retention; fraud-path requests restricted |
| Result artifacts | Authorized outputs | Restricted TTL |
| Audit ledger | Identity, query, authorization, disclosure events | Tamper-evident, compliance-defined; not deleted with a chat |
| Preferences | Chart and presentation preferences | User-configurable |

### Context window

Bounded per call: instructions 1.5–2k tokens; question; active request 300–800; last 3–5 exchanges 1–2k; summary 0.5–1k; referenced turns 0.5–1.5k; schema context 3–8k. Never summarize away metric definitions, filters, permissions or exact figures; summaries are for continuity, not facts.

## 14 API & execution contract

| Method | Endpoint | Purpose |
| --- | --- | --- |
| POST | `/v1/conversations` | Create conversation |
| GET | `/v1/conversations/{id}` | Authorized history and active-context chips |
| POST | `/v1/conversations/{id}/turns` | Submit question (`Idempotency-Key`, `conversation_version`) |
| GET | `/v1/runs/{id}/events` | SSE stream; resumes with `Last-Event-ID` |
| GET | `/v1/runs/{id}` | Run status and validated result |
| POST | `/v1/runs/{id}/resume` | Answer a clarification (`Idempotency-Key`, `conversation_version`) |
| POST | `/v1/runs/{id}/cancel` | Cancel; propagates to outstanding statements |
| POST | `/v1/conversations/{id}/undo` | Restore previous request (`Idempotency-Key`, `conversation_version`) |
| POST | `/v1/feedback` | Feedback bound to a `turn_id` and its evidence |
| POST | `/v1/reports` | Draft report from your own authorized results |
| POST | `/v1/reports/{id}/approval` | Approval by an authorized approver other than the requester |
| DELETE | `/v1/conversations/{id}` | Delete visible history; audit retained |

Every endpoint verifies ownership and current permissions; run IDs alone grant nothing (unknown or foreign runs return 404). SSE events are persisted and replayable: `turn.accepted`, `context.resolved`, `context.changed`, `clarification.required`, `metadata.retrieved`, `query.validated`, `query.running`, `query.completed`, `insight.generated`, `approval.required`, `response.completed`, `workflow.failed`, `workflow.cancelled`. Unverified numbers and model reasoning are never streamed.

## 15 Feedback & continuous improvement

- Feedback is bound to the exact turn, request, SQL hash and snapshot.
- User feedback is a signal, not ground truth; successful SQL is never auto-inserted into retrieval.
- Corrections are published only after review by an analyst other than the submitter, a passing SQL gateway check, removal of literal customer values, and a passing regression gate.
- Published examples are versioned and can be rolled back. This also defends the metadata RAG against poisoning through feedback.

## v1.2.1 amendment — executor isolation

The executor is deployed and enforced as its own service: it verifies the user's run-bound token from the IdP,
resolves entitlements itself, authorizes, compiles or re-validates SQL, applies RLS and disclosure control
(atomically per principal), and keeps its own ledger and audit. The agent role cannot assume the executor or
query roles, and the report worker has no warehouse access. Details, tests and the implemented-vs-designed
comparison: `docs/v1.2.1-executor-isolation.md`.

## v1.2.2 amendment — security hardening

Exploratory disclosure control, a shared transactional security store across executor replicas, case-level
fraud isolation, fail-closed production mode, execution budgets, artifact authorization and an identity-context
trust policy. Actual test results and the local-vs-AWS table: `docs/v1.2.2-security-hardening.md`.

## v1.2.3 amendment — hardening (no architecture change)

Strict exploratory measure grammar, disclosure-safe ranking, pairwise region-population differencing,
physical statement budget and shared run deadline, lease and fencing on the idempotency ledger,
cross-replica cancellation, persistent entitlements and audit, restricted-metric report access, a separate
worker execution role, and a retention policy. Details: `docs/v1.2.3-hardening.md`.

## 16 Global Enterprise Scaling Strategy (design only)

> **Architecture status: frozen.** The design and the service boundaries are frozen: a modular monolith
> (API + agent), an isolated SQL executor, an isolated report worker, and the IdP / Identity Center as the only
> token issuer. Work continues on implementation bugs, security fixes, AWS integration and benchmarking.
> Nothing in this section is implemented. The global-scale figures are **hypothetical design assumptions**.
> They are not measured results and not the statistics of any real bank. "Citi-scale" means a large
> multinational bank in general, not a description of Citi's actual systems.

### 16.1 Three views: implemented, proposed regional AWS, future global

| Component | Implemented in this repository | Proposed regional AWS (this bank) | Future global bank |
| --- | --- | --- | --- |
| Users / questions | Synthetic data and tests | 1,000 users, 2,000 per workday, 44,000 per month (§10) | 50,000 users, 300,000–500,000 per workday (assumed) |
| Shape | Modular monolith plus two isolated services, local or Docker Compose | Same shape on ECS Fargate, Multi-AZ (Terraform written, never applied) | Multi-region and multi-cell. Each cell runs the same shape |
| API + agent | One process; conversations and checkpoints in memory | Stateless replicas; conversations and LangGraph checkpoints in Aurora | Modular monolith per cell |
| SQL executor | Separate service, 2 replicas tested | Separate service, Redshift Data API with trusted identity propagation (adapter not built) | Domain-specific executors, one per data domain and security boundary |
| Warehouse / RLS | DuckDB with emulated RLS views | Redshift Serverless with native RLS and masking | Regional warehouses; data stays in its jurisdiction |
| Semantic layer | In-process compiler and registry | Internal module (MetricFlow-compatible) | Governed centrally, versioned, deployed per region |
| LLM | Offline rule-based stand-in; Bedrock adapter untested | Bedrock with token budgets | Regional LLM gateway: quotas, admission control, routing, cache |
| Privacy / security ledger | SQLite locally, PostgreSQL in CI | Aurora PostgreSQL | Partitioned by **data boundary** (§16.6) |
| Audit | In memory, per replica | Aurora plus export to S3 Object Lock | Partitioned per-cell streams, signed checkpoints (§16.7) |
| Identity | Demo Ed25519 IdP, development only | Corporate OIDC → IAM Identity Center → `AssumeRole` with user context | Enterprise-wide federation; the user's legal entity drives routing |
| Report worker | Separate component | ECS plus SQS | Independently scaled per cell |
| Routing | None | None (one deployment) | Thin, jurisdiction-aware cell router (§16.4) |

### 16.2 Workload assumptions and capacity (hypothetical)

Inputs: 300,000–500,000 questions in an 8-hour working day, a peak of 5× the average, 20 s mean latency, and
the §10 workflow mix (an average of 3.0 LLM calls, 1.89 warehouse statements, ~16,300 input and ~1,650 output
tokens per question).

| Quantity | 300,000 / day | 500,000 / day |
| --- | --- | --- |
| Average questions / s | 10.4 | 17.4 |
| Peak questions / s (5×) | 52 | 87 |
| Concurrent in-flight questions at peak (Little's law, 20 s) | ~1,040 | ~1,740 |
| LLM calls / s at peak | ~156 | ~260 |
| Warehouse statements / s at peak (before cache) | ~98 | ~164 |
| Input tokens / min at peak | ~51 M | ~85 M |
| Output tokens / min at peak | ~5.2 M | ~8.6 M |

At this scale the application tier is not the constraint. A horizontally scaled modular monolith handles
~1,700 concurrent requests if downstream capacity exists. The constraints are model throughput, warehouse
concurrency and database connections.

### 16.3 Cell-based deployment and static stability

- A **cell** is a complete, independent copy of the stack: API + agent, executors, report worker, Aurora,
  queues and cache, inside one approved region. A region can hold several cells, which isolates failures and
  business units (bulkheads).
- **Static stability:** cells keep serving with their last approved configuration, metric versions, policies
  and routing table if the global control plane is unavailable. The control plane distributes configuration;
  it is never on the request path.
- New configuration is rolled out cell by cell, with automatic rollback.

### 16.4 Jurisdiction-aware cell routing

- The router is a thin, horizontally scaled layer with a cached mapping. It is statically stable, like the
  cells.
- The routing key is not just `user_id`. It combines the user's **legal entity, data jurisdiction, business
  domain and authorized data scope**, taken from the federated identity.
- **Failover stays inside approved jurisdictions.** If an EU cell fails, EU users go to another approved EU
  cell. If none is available, they get a degraded "unavailable" response, never a US cell.

### 16.5 Regional LLM gateway and inference restrictions

- Model-specific quota and capacity planning, per region and account. Bedrock quotas differ by model, region
  and endpoint. Output tokens can consume quota at a higher rate.
- Admission control, priority queues and backpressure. A user gets "please wait", and the system does not
  fall over.
- Cost and throughput levers: smaller models for intent classification; deterministic certified compilation
  and templated answers, which use no SQL-writing LLM call; permission-aware answer caching, keyed by
  principal scope and snapshot.
- **Provisioned Throughput is an option to validate, not a requirement.** Whether it lowers cost depends on
  utilization and pricing.
- **Regional inference restriction:** cross-region inference can increase capacity, but it may process
  prompts in another region. In regulated jurisdictions it is limited to approved regions or disabled.

### 16.6 Cross-cell privacy enforcement

The shared ledger was introduced so that two executor replicas cannot be used to bypass differencing
protection. The same bypass reappears if two cells expose the **same dataset** with separate ledgers.

- The privacy enforcement boundary follows the **data access boundary**, not the cell boundary.
- A dataset reachable from one cell uses that cell's ledger.
- A dataset reachable from several cells (for example a global finance mart) uses one coordinated ledger for
  that dataset, or a single owning executor domain that all cells call.
- Colluding users cannot be stopped by any per-principal ledger. Group-level release limits or noise
  mechanisms would be needed, which is future research and out of scope.

### 16.7 Distributed, tamper-evident audit

- Audit streams are partitioned per cell; there is no single global hash chain, which would serialize every
  write.
- Each event is written durably before it is acknowledged; the chain is hash-linked within its partition;
  signed checkpoints are taken periodically; storage is immutable (S3 Object Lock).
- A central compliance view sees authorized **metadata** only. It does not copy regulated data across
  jurisdictions.

### 16.8 Data residency scope

Residency covers everything derived from regulated data, not just the warehouse: LLM prompts and responses,
embeddings and the vector store, the answer and result caches, logs, traces and telemetry, backups and
snapshots, report artifacts, and support or operator access.

### 16.9 Disaster recovery (illustrative targets, not approved SLAs)

| Component | Proposed RPO | Proposed RTO |
| --- | --- | --- |
| Security and privacy ledger | Zero acknowledged-transaction loss within the regional HA boundary (Multi-AZ) | 5 min |
| Conversation state | 5 min | 15 min |
| Analytics warehouse | 1 h | 60 min |
| Report artifacts | 15 min | 60 min |
| Audit records | Zero acknowledged-event loss | 15 min |

- Cross-region recovery goes only to approved jurisdictions.
- Aurora Global Database replication lag is typically under one second. The RPO of an **unplanned**
  cross-region failover depends on the actual lag at the moment of failure, so a one-second RPO is not
  guaranteed.
- **After any failover, fail closed:** privacy history, execution ledgers and authorization state are
  reconciled before sensitive analytical queries resume. Losing ledger entries would erase the record of
  earlier disclosures and weaken differencing protection. If security-state consistency cannot be
  established, sensitive queries stay blocked.

### 16.10 Downstream capacity planning

- **Bedrock:** tokens per minute and requests per minute per model and region; the gateway quotas in §16.5.
- **Redshift:** concurrency and RPU scaling, workload management queues per business unit (bulkheads), and a
  result cache. At peak, before caching, the warehouse sees ~100–165 statements per second (§16.2).
- **Aurora / PostgreSQL:** connection pooling sized per cell. **RDS Proxy is optional.** Its pinning
  behavior with transaction-scoped advisory locks (`pg_advisory_xact_lock`) and its multiplexing benefit must
  be benchmarked first.
- **Queues:** SQS depth-based scaling for reports, with backpressure to the API.
- Load tests run **per cell**, against the real downstream services, before any capacity claim.

### 16.11 Cost: keep the two numbers separate

| Measure (regional baseline, §10) | Value |
| --- | --- |
| Budgeted inference per question | $0.0758 |
| Total baseline AWS (inference + Redshift + other) per question | $5,978.30 / 44,000 ≈ **$0.1359** |
| Inference at 300,000–500,000 questions/day, current mix and rates, no caching | ≈ $0.50 M–$0.83 M per month (22 days) |

- Infrastructure cost does not scale linearly. It needs cell sizing and real benchmarks, so it is not
  extrapolated here.
- Optimization levers: caching, smaller models, templated certified answers and prompt reduction.
  Provisioned Throughput only where measured utilization justifies it. These lower cost but come with no
  guarantee of a specific saving.

### 16.12 What changes, and what does not

What stays the same at global scale:
- The modular monolith inside a cell.
- An executor isolated by security boundary.
- Identity propagated to the warehouse.
- Deterministic certified metrics.

What gets added, and only when scale justifies it:
- A cell router.
- A regional LLM gateway.
- Centrally governed semantic configuration.
- Domain-specific executors.
- A data-boundary-aware privacy ledger.
- Partitioned audit.

These are platform services shared by many teams, not a breakup of the agent into microservices.

## Technical appendices (planned)

| Appendix | Deep-dive |
| --- | --- |
| A | Database architecture, CDC and ETL |
| B | Metadata ingestion, chunking, embeddings and schema RAG |
| C | Multi-turn conversation and memory |
| D | MetricFlow and semantic layer |
| E | Text-to-SQL generation, validation and repair |
| F | Security, identity and statistical privacy |
| G | LangGraph orchestration and reliability |
| H | Analytics, visualization and reporting |
| I | Evaluation, feedback and LLMOps |
| J | Caching, latency, scalability and cost |
| K | AWS infrastructure, CI/CD and disaster recovery |
| L | Production code and GitHub repository |

## References

1. Federal Reserve SR 26-2 (Apr 17, 2026) — https://www.federalreserve.gov/supervisionreg/srletters/SR2602.htm
2. Redshift Data API trusted identity propagation — https://docs.aws.amazon.com/redshift/latest/mgmt/data-api-trusted-identity-propagation.html
3. AWS/Cisco enterprise NL2SQL — https://aws.amazon.com/blogs/machine-learning/enterprise-grade-natural-language-to-sql-generation-using-llms-balancing-accuracy-latency-and-scale/
4. MetricFlow (Apache 2.0 from v0.209.0) — https://github.com/dbt-labs/metricflow
5. AWS Bedrock GraphRAG Text-to-SQL architecture — https://aws.amazon.com/blogs/machine-learning/text-to-sql-solution-powered-by-amazon-bedrock/
6. PAR multi-tenant LLM analytics with row-level security — https://aws.amazon.com/blogs/machine-learning/multi-tenant-llm-analytics-with-row-level-security-how-we-built-a-secure-agent-on-aws/
7. AWS pricing — https://aws.amazon.com/bedrock/pricing/ · https://aws.amazon.com/redshift/pricing/
8. Engineering — https://github.com/tobymao/sqlglot · https://github.com/langchain-ai/langgraph · https://spider2-sql.github.io/
