# Enterprise BI & Text-to-SQL Agent (AWS reference architecture v1.2.3, design frozen)

A governed natural-language analytics agent for a US regional bank. Business users ask questions in plain
English across a multi-turn conversation; the agent turns them into **certified metric requests** (compiled
deterministically) or **validated exploratory SQL**, runs them under the **user's own identity**, investigates
measured changes, and returns evidence-linked answers, charts and approval-gated reports.

The design is in [`docs/architecture.md`](docs/architecture.md) (master architecture v1.2, frozen) and
[`docs/v1.2.1-executor-isolation.md`](docs/v1.2.1-executor-isolation.md) (security correction: the SQL executor
as an independently enforced service), and [`docs/v1.2.2-security-hardening.md`](docs/v1.2.2-security-hardening.md)
(exploratory disclosure control, shared transactional security store across executor replicas, case-level
isolation, fail-closed production mode, budgets, artifact authorization, identity-context trust policy; with
actual test results and an exact local-vs-AWS table), and [`docs/v1.2.3-hardening.md`](docs/v1.2.3-hardening.md)
(strict exploratory measures, pairwise differencing, physical budgets, fencing, cross-replica cancel,
persistent entitlements/audit, retention). This repository implements it end to end against a local
synthetic warehouse.

**Shape:** a modular monolith (API, LangGraph agent, conversation, schema RAG, semantic compiler) with two
selectively isolated components — the **SQL executor** (the only path to data; verifies the user's run-bound token,
resolves entitlements itself, authorizes, compiles/validates, applies RLS and disclosure control atomically) and
the **report worker** (no warehouse access) — plus an identity provider that is the only token signer.

> **Status — read this first.** Runs locally with DuckDB standing in for Redshift Serverless and an offline,
> deterministic stand-in for the model (`RuleBasedLLM`), so every control is exercised without AWS credentials.
> A Bedrock adapter and Terraform for AWS are included but **have not been run against an AWS account**.
> All data and figures are synthetic. Nothing here is benchmarked, load-tested or security-audited.

## What it demonstrates

| Principle | Where |
| --- | --- |
| The model proposes, deterministic code disposes: one canonical request format and a closed set of typed context changes | `contracts.py`, `conversation/resolver.py` |
| Certified metrics compiled without model-written formulas; metric versions pinned | `semantic/` |
| Positive-allowlist SQL gateway (SQLGlot AST): one SELECT, approved tables/columns/functions/joins, bound values, `SET_CONFIG` and catalogs blocked; repairable vs forbidden findings | `sqlsafety/validator.py` |
| Access enforced in the data layer, not the prompt: per-principal row-level-security views; explicit out-of-scope asks refused | `executor.py`, `security/authz.py` |
| Executor as a separate trust boundary: EdDSA tokens from the IdP, token exchange to a run-bound executor audience, entitlements from the executor's own directory, private service-to-service API | `identity/`, `executor_service/` |
| Statistical disclosure control: minimum group size, complementary suppression, differencing checks across query history | `privacy/disclosure.py` |
| Snapshot pinning by immutable versioned schemas (Redshift has no time travel) | `warehouse/seed.py`, `executor.py` |
| Multi-turn conversation: combine-or-split clarification, topic-switch scope confirmation, undo that re-validates, historical references under current permissions, chart-only turns with no new SQL | `conversation/`, `orchestration/workflow.py` |
| Concurrency and retries: atomic turn acceptance on `conversation_version` (409 on stale), `Idempotency-Key`, idempotent query ledger | `conversation/store.py`, `executor.py` |
| Bounded diagnostics with Decimal arithmetic, reconciliation to the certified total, "measured contributors, not causes" | `orchestration/workflow.py`, `analytics/insight.py` |
| Faithful narration: a model rewrite is accepted only if every number in it appears in the validated facts | `analytics/insight.py` |
| API contract with persisted, replayable SSE (`Last-Event-ID`), ownership checks, two-person report approval | `api/app.py`, `reports.py` |
| Reviewed feedback loop: corrections publish to retrieval only after independent review, gateway check and regression gate; rollback | `feedback/loop.py` |
| Tamper-evident audit ledger kept separate from deletable chat history | `audit.py` |

## Web UI

A React UI lives in [`frontend/`](frontend/README.md). It has demo sign-in, chat with live progress,
certified and exploratory badges, charts, an evidence panel, removable context chips with undo,
clarification buttons, and report requests with an approver inbox. Run it with `npm run dev` against the
local API, or use `docker compose up` and open http://localhost:8080. The UI only signs users in;
authorization stays on the server.

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

pytest -q                                   # 171 tests: contracts, security, executor, multi-replica, API, IaC
python -m bi_agent.demo                     # the v1.2 flagship conversation, end to end
python -m bi_agent.evaluation.harness       # 15 golden banking conversations, release gates
```

### Run as separate services (isolation)

```bash
docker compose up --build                   # ui :8080, idp :8090, api :8000; 2 executors + postgres private
TOKEN=$(curl -s -X POST localhost:8090/token -H 'Content-Type: application/json' -d '{"username":"cfo"}' \
        | python -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')
curl -s -X POST localhost:8000/v1/conversations -H "Authorization: Bearer $TOKEN"
```

### Single-process dev mode

`uvicorn bi_agent.api.main:app --port 8000` runs all three in one process (the boundaries are still enforced in
code, but one process is not isolation). In Swagger (`/docs`): call `POST /idp/token` with `{"username": "cfo"}`,
click **Authorize**, paste the `access_token`, then use the API. Users: `cfo`, `west_rm`, `ca_rm`, `analyst`,
`risk`, `fraud`.

## Example (synthetic data)

```
You: Show credit card revenue in California for Q3 2026
[certified] CA net card revenue: Q3 2026: $17.6M.
You: Compare it with the previous quarter
[certified] CA net card revenue: Q2 2026: $20.0M; Q3 2026: $17.6M. Change: −$2.4M (−12.0%).
You: Why did it decline?
[diagnostic] CA net card revenue declined 12.0% ... interest revenue −$1.2M (50.0% of the change);
interchange −$800.0K (33.3%); fee −$400.0K (16.7%). These are measured contributors, not established causes.
You: Include Texas
[clarification] Should I show state_code combined, or side by side?
```

## Layout

```
src/bi_agent/
  identity/               demo IdP (only signer), token verification, token exchange
  executor_service/       SQL executor service: entitlements, authz, compile, gateway, RLS, disclosure, ledger
  stack.py                wires local (one process) or distributed (HTTP) mode
  contracts.py            canonical request + typed context-change operations
  business_calendar.py    data-date-relative periods, holidays
  entities.py             governed synonyms -> canonical values; ambiguity detection
  semantic/               certified metric registry and deterministic compiler
  sqlsafety/              SQL gateway (positive allowlist) and RLS rewrite
  security/               principals and authorization
  privacy/                disclosure control
  executor.py             identity-scoped, idempotent execution with timeouts and cancellation
  retrieval/              schema RAG (auth filter -> hybrid search -> join expansion)
  llm/                    model interface, offline stand-in, Bedrock adapter, versioned prompts
  conversation/           resolver (merge, clarify, topic switch) and stores (versions, undo, lifecycles)
  orchestration/          LangGraph workflow and persisted run events
  analytics/              Decimal decomposition, chart rules, number verification
  reports.py, feedback/   approval-gated reports, reviewed feedback publishing
  api/                    FastAPI + SSE
  evaluation/             conversation-level harness
evaluation/golden/        15 complete banking conversations
terraform/                AWS reference deployment (validated, not applied)
docs/                     architecture v1.2 and appendix status
```

## Using Bedrock instead of the offline model

```bash
pip install -e ".[aws]"
export BI_AGENT_LLM=bedrock BI_AGENT_BEDROCK_REGION=us-east-1 \
       BI_AGENT_INTERPRET_MODEL=<approved model or geographic inference profile> \
       BI_AGENT_SQL_MODEL=<approved model or geographic inference profile>
python -m bi_agent.evaluation.harness
```

The adapter refuses global inference profiles. Expect the evaluation numbers to change: the bundled golden set
was written alongside the offline stand-in, so its 100% pass rate shows the deterministic pipeline works, not
that a real model is accurate.

## Known limitations

- DuckDB RLS views emulate Redshift RLS; a demo IdP and a shared service secret stand in for the enterprise IdP,
  IAM Identity Center token exchange and SigV4/mTLS. Trusted identity propagation is modeled (run-bound executor
  tokens, separate `executor_task` and `query` roles) but not wired to AWS.
- The disclosure population uses max daily distinct customers as a proxy; production needs privacy-aware
  distinct counts in the marts.
- Executor security state (privacy history, reservations, idempotency ledger with fencing, token uses, budgets,
  cancel requests, entitlements, audit) is in a shared transactional store (PostgreSQL / SQLite). Conversations,
  LangGraph checkpoints and the result cache are still in-memory per process; Aurora, the durable LangGraph checkpointer and the SQS worker loop are the production path.
- `BI_AGENT_ENV=production` fails closed and cannot start until the enterprise identity (Identity Center) and
  Redshift Data API adapters exist. Full list: [`docs/v1.2.2-security-hardening.md`](docs/v1.2.2-security-hardening.md) §5.
- Reports render HTML; PDF export and QuickSight integration are not implemented.
