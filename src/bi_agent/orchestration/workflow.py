"""The governed analytics workflow as a LangGraph state machine (v1.2 §05-06).

Graph state holds references and control data only (ids, status, small typed
request); messages, results and credentials live in their stores. Model-assisted
nodes: interpret (intent + context in one call), exploratory SQL generation, narration.
Everything that touches data, identity or permissions is deterministic.

    interpret -> resolve -> [clarify | viz | historical | authorize]
    authorize -> route -> certified | exploratory | diagnostic | report -> respond
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, TypedDict

import duckdb
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph

from bi_agent import business_calendar as cal
from bi_agent.analytics.insight import (
    choose_chart,
    decompose,
    fmt,
    money,
    numbers_in,
    pct,
    verify_numbers,
)
from bi_agent.audit import AuditLedger
from bi_agent.cache import ResultCache, cache_key
from bi_agent.contracts import (
    AnalyticalRequest,
    ContextChangeProposal,
    ConversationIntent,
    Filter,
    FilterOp,
    ProposalRejected,
    Route,
)
from bi_agent.conversation import resolver
from bi_agent.conversation.store import Conversation, ConversationStore, StoredResult, Turn, TurnStatus
from bi_agent.executor import Executor, QueryCancelled, QueryTimeout
from bi_agent.llm.base import InterpretContext, LLMClient, Usage
from bi_agent.llm.prompts import PROMPT_VERSION
from bi_agent.orchestration.events import RunLog
from bi_agent.privacy.disclosure import apply_min_group, differencing_check
from bi_agent.retrieval.schema_rag import SchemaRetriever
from bi_agent.security.authz import Principal, Unauthorized, authorize
from bi_agent.semantic.compiler import CompiledQuery, compile_request, snapshot_schema
from bi_agent.semantic.registry import METRICS
from bi_agent.sqlsafety.validator import validate

MAX_DIAGNOSTIC_QUERIES = 8
MAX_SQL_REPAIRS = 2
PRICE_IN, PRICE_OUT = Decimal("3") / 1_000_000, Decimal("15") / 1_000_000
LABELS = {"state_code": "state", "customer_segment": "segment", "sales_region": "region", "product": "product",
          "product_line": "product line"}


class GraphState(TypedDict, total=False):
    run_id: str
    conversation_id: str
    turn_id: str
    question: str
    proposal: dict
    request: dict
    viz: str
    clarification: dict
    answer: dict
    status: str
    error: str


@dataclass
class TurnContext:
    principal: Principal
    conversation: Conversation
    turn: Turn
    log: RunLog
    notes: list[str] = field(default_factory=list)
    diff: dict | None = None
    query_ids: list[str] = field(default_factory=list)
    queries_used: int = 0
    usage_before: Usage | None = None


class BudgetExceeded(RuntimeError):
    pass


class Agent:
    """Wires stores, executor, model and policies; one instance per process."""

    def __init__(self, con: duckdb.DuckDBPyConnection, llm: LLMClient, store: ConversationStore | None = None):
        self.con = con
        self.llm = llm
        self.executor = Executor(con)
        self.store = store or ConversationStore()
        self.cache = ResultCache()
        self.audit = AuditLedger()
        self.retriever = SchemaRetriever()
        self.runs: dict[str, RunLog] = {}
        self.history: dict[str, list[AnalyticalRequest]] = {}  # per principal, for differencing checks
        self._ctx: dict[str, TurnContext] = {}
        self.graph = self._build_graph()

    # ------------------------------------------------------------------ helpers
    def snapshots(self) -> dict[str, str]:
        latest = self.executor.latest_snapshot()
        return {d: latest for d in ("card_banking", "lending", "fraud")}

    def data_date(self) -> date:
        return self.executor.snapshot_watermark(self.executor.latest_snapshot()) - timedelta(days=1)

    def _ctx_of(self, state: GraphState) -> TurnContext:
        return self._ctx[state["run_id"]]

    def _check_cancel(self, tc: TurnContext) -> None:
        if tc.log.cancelled:
            raise QueryCancelled("cancelled by user")

    # ------------------------------------------------------------------ execution
    def execute(self, tc: TurnContext, req: AnalyticalRequest, logical: str) -> tuple[list[dict], CompiledQuery]:
        self._check_cancel(tc)
        if tc.queries_used >= MAX_DIAGNOSTIC_QUERIES:
            raise BudgetExceeded("query budget exhausted")
        compiled = compile_request(req)
        check = validate(compiled.sql, snapshot_schema(req.snapshot_id))
        if not check.ok:
            raise ProposalRejected("certified compiler produced invalid SQL (escalated): " + check.feedback())
        tc.log.emit("query.validated", {"source": "certified", "metric_id": req.metric_id})
        hist = self.history.setdefault(tc.principal.principal_ref, [])
        problem = differencing_check(req, hist, lambda r, d, v: self._population(tc.principal, r, d, v))
        if problem:
            raise Unauthorized(problem)
        key = cache_key(tc.principal, req, compiled.sql)
        cached = self.cache.get(key)
        if cached is not None:
            rows, qid = cached
            tc.query_ids.append(qid)
            return [dict(r) for r in rows], compiled
        tc.log.emit("query.running", {"logical_id": logical})
        res = self.executor.run(tc.principal, compiled.sql, compiled.params, req.snapshot_id,
                                logical_id=f"{tc.turn.turn_id}:{logical}", run_id=tc.turn.run_id)
        tc.queries_used += 1
        tc.query_ids.append(res.query_id)
        tc.log.emit("query.completed", {"query_id": res.query_id, "rows": len(res.rows), "truncated": res.truncated})
        hist.append(req)
        self.audit.record("query.executed", tc.principal.principal_ref, query_id=res.query_id,
                          request_id=req.request_id, metric_id=req.metric_id, snapshot_id=req.snapshot_id,
                          sql_hash=res.sql_hash, filters=[f.model_dump(mode="json") for f in req.filters])
        self.cache.put(key, (res.rows, res.query_id))
        return [dict(r) for r in res.rows], compiled

    def _population(self, principal: Principal, req: AnalyticalRequest, dim: str, values: set[str]) -> int:
        probe = req.model_copy(update={
            "request_id": "probe", "dimensions": (), "comparison": None, "ranking": None,
            "filters": tuple(f for f in req.filters if f.dimension != dim)
            + (Filter(dimension=dim, op=FilterOp.IN, values=tuple(sorted(values))),),
        })
        probe = AnalyticalRequest.model_validate(probe.model_dump())
        c = compile_request(probe)
        r = self.executor.run(principal, c.sql, c.params, probe.snapshot_id, logical_id=f"probe:{uuid.uuid4().hex}")
        return min((row.get("_population") or 0) for row in r.rows) if r.rows else 0

    def disclose(self, tc: TurnContext, rows: list[dict], compiled: CompiledQuery,
                 req: AnalyticalRequest) -> list[dict]:
        exempt = req.case_id is not None and req.case_id in tc.principal.fraud_cases
        out = apply_min_group(rows, compiled.disclosure_column, exempt=exempt)
        tc.notes.extend(out.notes)
        return out.rows

    # ------------------------------------------------------------------ graph nodes
    def n_interpret(self, state: GraphState) -> GraphState:
        tc = self._ctx_of(state)
        c = tc.conversation
        active = self.store.active_request(c)
        ctx = InterpretContext(
            data_date=self.data_date(), active=active,
            recent_questions=[t.question for t in c.turns[-6:-1]], summary=c.summary,
            pending_question=c.pending_question,
        )
        proposal = self.llm.interpret(state["question"], ctx)
        return {"proposal": proposal.model_dump(mode="json")}

    def n_resolve(self, state: GraphState) -> GraphState:
        tc = self._ctx_of(state)
        c = tc.conversation
        proposal = ContextChangeProposal.model_validate(state["proposal"])
        active = self.store.active_request(c)
        if c.pending_proposal is not None and proposal.intent != ConversationIntent.CLARIFY_ANSWER:
            # A new question supersedes the open clarification; the last successful context stays.
            self.store.cancel_pending(c)
        if proposal.intent == ConversationIntent.HISTORICAL_REFERENCE:
            return {"status": "historical"}
        if proposal.intent == ConversationIntent.REPORT:
            return {"status": "report"}
        if "exploratory" in proposal.question_needs:
            tc.log.emit("context.resolved", {"intent": proposal.intent.value, "route": "exploratory"})
            return {"status": "exploratory"}
        out = resolver.resolve(proposal, active, self.snapshots(), self.data_date(), pending=c.pending_proposal)
        tc.notes.extend(out.notes)
        if out.clarification:
            # Keep the proposal to replay once the user answers (unless it was itself the answer).
            pending = c.pending_proposal if proposal.intent == ConversationIntent.CLARIFY_ANSWER else proposal
            if out.clarification.kind == "combine_or_split":
                pending = proposal.model_copy(update={"question_needs": ("combine_or_split",)})
            elif out.clarification.kind == "confirm_scope":
                pending = proposal
            return {"status": "clarification", "clarification": {
                "question": out.clarification.question, "options": out.clarification.options,
                "kind": out.clarification.kind, "pending": pending.model_dump(mode="json") if pending else None}}
        assert out.request is not None
        tc.diff = out.diff.as_event()
        tc.log.emit("context.resolved", {"intent": proposal.intent.value, "route": out.request.route.value,
                                         "metric_id": out.request.metric_id})
        if not out.diff.empty or out.notes:
            tc.log.emit("context.changed", {**out.diff.as_event(), "notes": out.notes})
        upd: GraphState = {"request": out.request.model_dump(mode="json")}
        if out.viz:
            upd["viz"] = out.viz
            upd["status"] = "viz"
        return upd

    def n_authorize(self, state: GraphState) -> GraphState:
        tc = self._ctx_of(state)
        req = AnalyticalRequest.model_validate(state["request"])
        if not self.executor.snapshot_exists(req.snapshot_id):
            raise ProposalRejected(f"snapshot {req.snapshot_id} is no longer available")
        decision = authorize(tc.principal, req)
        tc.notes.extend(decision.notes)
        return {}

    def n_certified(self, state: GraphState) -> GraphState:
        tc = self._ctx_of(state)
        req = AnalyticalRequest.model_validate(state["request"])
        rows, compiled = self.execute(tc, req, "base")
        rows = self.disclose(tc, rows, compiled, req)
        return {"answer": self.answer_for(tc, req, rows, state.get("viz"))}

    def n_viz(self, state: GraphState) -> GraphState:
        tc = self._ctx_of(state)
        req = AnalyticalRequest.model_validate(state["request"])
        last = next((self.store.results[t.result_id] for t in reversed(tc.conversation.turns)
                     if t.result_id and t.result_id in self.store.results), None)
        reusable = (last is not None and last.request_id == req.request_id
                    and last.permission_version == tc.principal.permission_version
                    and last.snapshot_id == req.snapshot_id and last.owner == tc.principal.principal_ref)
        if reusable:
            tc.notes.append("Re-charted the previous authorized result; no new query was run.")
            rows = [dict(r) for r in last.rows]
            tc.query_ids.extend(last.query_ids)
        else:
            authorize(tc.principal, req)
            rows, compiled = self.execute(tc, req, "viz")
            rows = self.disclose(tc, rows, compiled, req)
        return {"answer": self.answer_for(tc, req, rows, state.get("viz"), reuse_request=True)}

    def n_historical(self, state: GraphState) -> GraphState:
        tc = self._ctx_of(state)
        c = tc.conversation
        proposal = ContextChangeProposal.model_validate(state["proposal"])
        wanted_comparison = "ref:first_comparison" in proposal.question_needs
        target = None
        for rid in c.request_history:
            r, _ = self.store.requests[rid]
            if not wanted_comparison or r.comparison is not None:
                target = r
                break
        if target is None:
            return {"status": "clarification", "clarification": {
                "question": "I couldn't find that earlier result in this conversation. Which one do you mean?",
                "options": [], "kind": "historical_reference", "pending": None}}
        req = target.model_copy(update={"request_id": resolver.new_request_id()})
        if not self.executor.snapshot_exists(req.snapshot_id):
            raise ProposalRejected("that earlier result's data snapshot has been retired")
        authorize(tc.principal, req)  # current permissions, not the ones in force back then
        tc.notes.append(f"Re-ran your earlier request on its original snapshot ({req.snapshot_id}).")
        rows, compiled = self.execute(tc, req, "historical")
        rows = self.disclose(tc, rows, compiled, req)
        return {"request": req.model_dump(mode="json"), "answer": self.answer_for(tc, req, rows, None)}

    def n_exploratory(self, state: GraphState) -> GraphState:
        tc = self._ctx_of(state)
        base = AnalyticalRequest.model_validate(state["request"]) if state.get("request") else None
        period = cal.resolve(state["question"], self.data_date())
        if period is None:
            y, q = cal.quarter_of(self.data_date())
            s, e = cal.quarter_bounds(y, q)
        else:
            s, e = period.start, period.end_exclusive
        snapshot = self.snapshots()["card_banking"]
        schema = snapshot_schema(snapshot)
        ctx = self.retriever.context_for(state["question"], tc.principal.roles)
        tc.log.emit("metadata.retrieved", {"tables": ctx["tables"], "docs": len(ctx["docs"])})
        feedback = None
        draft = None
        for attempt in range(MAX_SQL_REPAIRS + 1):
            self._check_cancel(tc)
            draft = self.llm.generate_sql(state["question"], ctx, schema, feedback, attempt)
            check = validate(draft.sql, schema)
            if check.ok:
                tc.log.emit("query.validated", {"source": "exploratory", "attempt": attempt})
                break
            if check.forbidden:
                self.audit.record("sql.rejected", tc.principal.principal_ref, findings=check.feedback())
                raise Unauthorized("the generated query used a forbidden construct and was rejected")
            feedback = check.feedback()
        else:
            raise ProposalRejected("could not produce valid SQL within the repair budget")
        assert draft is not None
        if "fact_fraud_alerts" in draft.sql and not (tc.principal.roles & {"fraud_analyst", "risk_manager", "cfo"}):
            raise Unauthorized("fraud data requires an authorized role")
        params = {**draft.params, "start_date": s, "end_date": e}
        tc.log.emit("query.running", {"logical_id": "exploratory"})
        res = self.executor.run(tc.principal, draft.sql, params, snapshot,
                                logical_id=f"{tc.turn.turn_id}:exploratory", run_id=tc.turn.run_id)
        tc.queries_used += 1
        tc.query_ids.append(res.query_id)
        tc.log.emit("query.completed", {"query_id": res.query_id, "rows": len(res.rows)})
        self.audit.record("query.executed", tc.principal.principal_ref, query_id=res.query_id, route="exploratory",
                          sql_hash=res.sql_hash, snapshot_id=snapshot)
        disc = apply_min_group(res.rows, "_population" if "_population" in res.columns else None)
        tc.notes.extend(disc.notes)
        tc.notes.append("Exploratory result: generated SQL over governed tables, not a certified metric.")
        req = (base or AnalyticalRequest(
            request_id=resolver.new_request_id(), domain="card_banking", metric_id="net_card_revenue",
            metric_version="v3", start=s, end_exclusive=e, snapshot_id=snapshot)).model_copy(
            update={"route": Route.EXPLORATORY, "start": s, "end_exclusive": e})
        lines = [f"{r.get('state_code', '')}: {money(r['value'])} per customer" for r in disc.rows]
        text = "Revenue per active customer (exploratory): " + "; ".join(lines) + "."
        return {"request": req.model_dump(mode="json"),
                "answer": self._package(tc, req, disc.rows, text, {"type": "bar", "x": "state_code", "y": "value"},
                                        certified=False, sql_hash=res.sql_hash)}

    def n_diagnostic(self, state: GraphState) -> GraphState:
        tc = self._ctx_of(state)
        req = AnalyticalRequest.model_validate(state["request"])
        m = METRICS[req.metric_id]
        gran = "quarter"
        if req.comparison:
            a, b = (req.comparison.start, req.comparison.end_exclusive), (req.start, req.end_exclusive)
            (prev_s, prev_e), (cur_s, cur_e) = sorted([a, b])
        elif req.time_granularity == "quarter" or (req.end_exclusive - req.start).days <= 92:
            cur_s, cur_e = req.start, req.end_exclusive
            prev_s, prev_e = cal.previous_period(cur_s, cur_e)
            if (cur_e - cur_s).days > 92:  # multi-quarter range: compare its first and last quarter
                y, q = cal.quarter_of(cur_e - timedelta(days=1))
                cur_s, cur_e = cal.quarter_bounds(y, q)
                prev_s, prev_e = cal.quarter_bounds(*cal.quarter_of(req.start))
        else:  # a monthly trend: compare its first and last month
            gran = req.time_granularity
            prev_s = date(req.start.year, req.start.month, 1)
            last = req.end_exclusive - timedelta(days=1)
            cur_s = date(last.year, last.month, 1)
            prev_e = date(prev_s.year + prev_s.month // 12, prev_s.month % 12 + 1, 1)
            cur_e = req.end_exclusive
        scope = req.model_copy(update={"dimensions": (), "ranking": None, "start": prev_s, "end_exclusive": cur_e,
                                       "comparison": None, "time_granularity": gran})

        def totals(metric_id: str) -> tuple[Decimal, Decimal]:
            mm = METRICS[metric_id]
            r = scope.model_copy(update={"metric_id": mm.metric_id, "metric_version": mm.version,
                                         "request_id": resolver.new_request_id()})
            rows, compiled = self.execute(tc, r, f"diag:{metric_id}")
            rows = self.disclose(tc, rows, compiled, r)
            by = {row["period_start"]: row["value"] for row in rows}
            b, a = by.get(prev_s), by.get(cur_s)
            if b is None or a is None:
                raise ProposalRejected("a period needed for the comparison is missing or suppressed")
            return Decimal(str(b)), Decimal(str(a))

        before, after = totals(m.metric_id)
        label_prev = _period_label(prev_s, prev_e, gran)
        label_cur = _period_label(cur_s, cur_e, gran)
        facts: dict[str, Any] = {"metric": m.metric_id, "before": str(before), "after": str(after)}
        if m.kind == "sum" and m.components:
            comps = {}
            for cid in m.components:
                if tc.queries_used >= MAX_DIAGNOSTIC_QUERIES - 1:
                    tc.notes.append("Query budget reached; decomposition is partial.")
                    break
                comps[cid] = totals(cid)
            dec = decompose(before, after, comps)
            if not dec.reconciled:
                raise ProposalRejected("component totals do not reconcile to the certified metric; withheld")
            names = {c: METRICS[c].description.replace("Recognized card ", "").replace(" revenue", "")
                     for c in comps}
            direction = "declined" if dec.change < 0 else "increased"
            parts = [f"{names[c.component]} revenue {money(c.change)} ({pct(c.share_pct)} of the change)"
                     for c in dec.contributions]
            text = (f"{_scope_text(req)} {_metric_name(m)} {direction} "
                    f"{pct(abs(dec.change_pct))}, from {money(before)} in {label_prev} to {money(after)} in "
                    f"{label_cur} ({money(dec.change)}). Measured contributors: " + "; ".join(parts) + ". "
                    "These are measured contributors, not established causes.")
            rows = [{"component": c.component, "change": c.change, "share_pct": c.share_pct}
                    for c in dec.contributions]
            facts["contributions"] = [(c.component, str(c.change)) for c in dec.contributions]
        else:
            # Non-additive metric: compare by product, report the largest measured movers.
            r = scope.model_copy(update={"dimensions": ("product",), "request_id": resolver.new_request_id()})
            prow, compiled = self.execute(tc, r, "diag:by_product")
            prow = self.disclose(tc, prow, compiled, r)
            moves = []
            for p in {row["product"] for row in prow}:
                vals = {row["period_start"]: row["value"] for row in prow if row["product"] == p}
                if vals.get(prev_s) is not None and vals.get(cur_s) is not None:
                    moves.append((Decimal(str(vals[cur_s])) - Decimal(str(vals[prev_s])), p))
            moves.sort(reverse=True)
            delta = after - before
            top = ", ".join(f"{p} ({'+' if d >= 0 else '−'}{abs(d * 100).quantize(Decimal('0.01'))} pts)"
                            for d, p in moves[:3])
            text = (f"{_scope_text(req)} {m.metric_id.replace('_', ' ')} moved from {fmt(before, m.unit)} in "
                    f"{label_prev} to {fmt(after, m.unit)} in {label_cur} "
                    f"({'+' if delta >= 0 else '−'}{abs(delta * 100).quantize(Decimal('0.01'))} pts). "
                    f"Largest measured movers by product: {top}. "
                    "These are measured contributors, not established causes.")
            rows = [{"product": p, "change_pts": (d * 100).quantize(Decimal("0.01"))} for d, p in moves]
        tc.log.emit("insight.generated", {"route": "diagnostic"})
        answer = self._package(tc, req, rows, text, {"type": "bar", "x": list(rows[0].keys())[0] if rows else None,
                                                       "y": list(rows[0].keys())[1] if rows else None},
                               certified=True)
        return {"answer": answer}

    def n_report(self, state: GraphState) -> GraphState:
        tc = self._ctx_of(state)
        results = [self.store.results[t.result_id] for t in tc.conversation.turns
                   if t.result_id in self.store.results and t.status == TurnStatus.SUCCEEDED]
        if not results:
            raise ProposalRejected("there are no results in this conversation to report on yet")
        tc.log.emit("approval.required", {"result_ids": [r.result_id for r in results[-4:]]})
        return {"status": "report", "answer": {
            "text": "Draft report requested. Submit POST /v1/reports with these result ids; an approver other "
                    "than you must approve it before it can be shared.",
            "route": "report", "report_result_ids": [r.result_id for r in results[-4:]], "rows": [],
            "evidence": {}, "notes": [], "certified": False}}

    # ------------------------------------------------------------------ answers
    def answer_for(self, tc: TurnContext, req: AnalyticalRequest, rows: list[dict], viz: str | None,
                   reuse_request: bool = False) -> dict:
        m = METRICS[req.metric_id]
        labels: dict[date, str] = {}
        step = {"month": 1, "quarter": 3, "year": 12}.get(req.time_granularity, 3)
        for s_, e_ in [(req.start, req.end_exclusive)] + (
                [(req.comparison.start, req.comparison.end_exclusive)] if req.comparison else []):
            d = date(s_.year, s_.month, 1)
            while d < e_:
                labels[d] = _period_label(d, None, req.time_granularity)
                mi = d.year * 12 + d.month - 1 + step
                d = date(mi // 12, mi % 12 + 1, 1)
        dims = list(req.dimensions)
        for r in rows:
            if isinstance(r.get("period_start"), str):
                r["period_start"] = date.fromisoformat(r["period_start"])
        if not rows:
            text = f"No {m.metric_id.replace('_', ' ')} records match {_scope_text(req).lower()} for this period."
        elif not dims:
            parts = [f"{labels.get(r['period_start'], r['period_start'])}: {fmt(r['value'], m.unit)}" for r in rows]
            text = f"{_scope_text(req)} {_metric_name(m)}: " + "; ".join(parts) + "."
            vals = [r["value"] for r in rows if r.get("value") is not None]
            if len(rows) == 2 and len(vals) == 2 and m.unit != "ratio":
                a, b = Decimal(str(vals[0])), Decimal(str(vals[1]))
                ch = b - a
                text += f" Change: {money(ch)} ({pct(ch / a * 100) if a else 'n/a'})."
        else:
            shown = rows[:8]
            parts = []
            for r in shown:
                key = ", ".join(str(r.get(d)) for d in dims)
                period = labels.get(r["period_start"], "")
                parts.append(f"{key}{' (' + period + ')' if len(labels) > 1 else ''}: {fmt(r.get('value'), m.unit)}")
            text = f"{_scope_text(req)} {_metric_name(m)} by {', '.join(LABELS.get(d, d) for d in dims)}: " \
                + "; ".join(parts) + ("; …" if len(rows) > 8 else "") + "."
        chart = choose_chart(["period_start", *dims, "value"], rows, viz, parts_of_whole=m.kind == "sum")
        if chart.get("note"):
            tc.notes.append(chart["note"])
        tc.log.emit("insight.generated", {"route": req.route.value})
        return self._package(tc, req, rows, text, chart, certified=True)

    def _package(self, tc: TurnContext, req: AnalyticalRequest, rows: list[dict], draft: str, chart: dict,
                 certified: bool, sql_hash: str | None = None) -> dict:
        allowed = numbers_in(draft)
        text = self.llm.narrate({"rows": rows[:20]}, draft)
        if not verify_numbers(text, allowed):
            text = draft  # never deliver a number the facts don't contain
        watermark = self.executor.snapshot_watermark(req.snapshot_id)
        used = Usage()
        if tc.usage_before is not None:
            u = self.llm.usage
            used = Usage(u.calls - tc.usage_before.calls, u.input_tokens - tc.usage_before.input_tokens,
                         u.output_tokens - tc.usage_before.output_tokens)
        return {
            "text": text, "route": req.route.value, "certified": certified and req.route != Route.EXPLORATORY,
            "rows": _jsonable(rows), "chart": chart, "notes": list(dict.fromkeys(tc.notes)),
            "active_context": _context_chips(req),
            "evidence": {
                "query_ids": list(tc.query_ids), "metric_id": req.metric_id if certified else None,
                "metric_version": req.metric_version if certified else None, "snapshot_id": req.snapshot_id,
                "data_through": str(watermark - timedelta(days=1)) if watermark else None,
                "filters": [f.model_dump(mode="json") for f in req.filters], "sql_hash": sql_hash,
                "prompt_version": PROMPT_VERSION, "llm_calls": used.calls,
                "est_inference_usd": str((PRICE_IN * used.input_tokens + PRICE_OUT * used.output_tokens)
                                         .quantize(Decimal("0.0001"))),
            },
        }

    # ------------------------------------------------------------------ graph
    def _build_graph(self):
        g = StateGraph(GraphState)
        nodes = {"interpret": self.n_interpret, "resolve": self.n_resolve, "authorize": self.n_authorize,
                 "certified": self.n_certified, "viz": self.n_viz, "historical": self.n_historical,
                 "exploratory": self.n_exploratory, "diagnostic": self.n_diagnostic, "report": self.n_report}
        for name, fn in nodes.items():
            g.add_node(name, fn)
        g.add_edge(START, "interpret")
        g.add_edge("interpret", "resolve")

        def after_resolve(s: GraphState) -> str:
            st = s.get("status")
            if st == "clarification":
                return END
            if st in ("viz", "historical", "report", "exploratory"):
                return st
            return "authorize"

        g.add_conditional_edges("resolve", after_resolve,
                                ["authorize", "viz", "historical", "report", "exploratory", END])

        def route(s: GraphState) -> str:
            return "diagnostic" if s["request"].get("route") == "diagnostic" else "certified"

        g.add_conditional_edges("authorize", route, ["certified", "diagnostic"])
        for n in ("certified", "viz", "historical", "exploratory", "diagnostic", "report"):
            g.add_edge(n, END)
        return g.compile(checkpointer=MemorySaver())

    # ------------------------------------------------------------------ entry points
    def start_run(self, principal: Principal, conversation: Conversation, turn: Turn) -> RunLog:
        log = RunLog(turn.run_id, principal.principal_ref)
        self.runs[turn.run_id] = log
        log.emit("turn.accepted", {"turn_id": turn.turn_id, "conversation_version": conversation.version})
        return log

    def run_turn(self, principal: Principal, conversation: Conversation, turn: Turn) -> dict:
        log = self.runs.get(turn.run_id) or self.start_run(principal, conversation, turn)
        tc = TurnContext(principal, conversation, turn, log, usage_before=Usage(**vars(self.llm.usage)))
        self._ctx[turn.run_id] = tc
        turn.status = TurnStatus.RUNNING
        self.audit.record("turn.started", principal.principal_ref, conversation_id=conversation.conversation_id,
                          turn_id=turn.turn_id, question_chars=len(turn.question))
        try:
            if turn.kind == "undo":
                final = self._undo(tc)
            else:
                final = self.graph.invoke(
                    {"run_id": turn.run_id, "conversation_id": conversation.conversation_id,
                     "turn_id": turn.turn_id, "question": turn.question},
                    config={"configurable": {"thread_id": turn.run_id}},
                )
            return self._finish(tc, final)
        except QueryCancelled as e:
            self.store.finish_turn(conversation, turn, TurnStatus.CANCELLED, {"text": str(e)})
            log.emit("workflow.cancelled", {"reason": str(e)})
            return {"status": "cancelled"}
        except Unauthorized as e:
            self.audit.record("access.denied", principal.principal_ref, turn_id=turn.turn_id, reason=str(e))
            self.store.finish_turn(conversation, turn, TurnStatus.REJECTED, {"text": str(e)})
            log.emit("workflow.failed", {"code": "forbidden", "message": str(e)})
            return {"status": "rejected", "message": str(e)}
        except (ProposalRejected, BudgetExceeded, QueryTimeout, ValueError) as e:
            self.store.finish_turn(conversation, turn, TurnStatus.FAILED, {"text": str(e)})
            log.emit("workflow.failed", {"code": type(e).__name__, "message": str(e)})
            return {"status": "failed", "message": str(e)}
        finally:
            self._ctx.pop(turn.run_id, None)

    def _finish(self, tc: TurnContext, final: dict) -> dict:
        c, turn = tc.conversation, tc.turn
        if final.get("status") == "clarification":
            cl = final["clarification"]
            pending = ContextChangeProposal.model_validate(cl["pending"]) if cl.get("pending") else None
            self.store.finish_turn(c, turn, TurnStatus.CLARIFICATION, {"text": cl["question"],
                                                                     "options": cl["options"]},
                                   pending=pending, pending_question=cl["question"])
            tc.log.emit("clarification.required", {"question": cl["question"], "options": cl["options"],
                                                   "kind": cl["kind"]})
            return {"status": "clarification", **cl}
        answer = final["answer"]
        req = AnalyticalRequest.model_validate(final["request"]) if final.get("request") else None
        result = None
        if req is not None and final.get("status") != "report":
            result = StoredResult(f"res_{uuid.uuid4().hex[:10]}", req.request_id, tc.principal.principal_ref,
                                  tc.principal.permission_version, req.snapshot_id, answer["rows"],
                                  list(answer["rows"][0].keys()) if answer["rows"] else [], list(tc.query_ids),
                                  answer["route"])
        is_viz = final.get("status") == "viz"
        self.store.finish_turn(c, turn, TurnStatus.SUCCEEDED, answer,
                               request=None if is_viz or final.get("status") == "report" else req, result=result)
        if is_viz:
            turn.request_id = req.request_id if req else None
        answer = {**answer, "turn_id": turn.turn_id, "result_id": result.result_id if result else None,
                  "conversation_version": c.version, "context_diff": tc.diff}
        tc.log.emit("response.completed", answer)
        return {"status": "succeeded", **answer}

    def _undo(self, tc: TurnContext) -> dict:
        c = tc.conversation
        prev = self.store.previous_successful(c)
        if prev is None:
            raise ProposalRejected("there is nothing to undo")
        req = prev.model_copy(update={"request_id": resolver.new_request_id()})
        # Undo restores a REQUEST, re-validated against today's rules - never a cached answer.
        if not self.executor.snapshot_exists(req.snapshot_id):
            raise ProposalRejected("the earlier request's snapshot has been retired")
        authorize(tc.principal, req)
        tc.diff = resolver.diff_requests(self.store.active_request(c), req).as_event()
        tc.log.emit("context.changed", {**tc.diff, "notes": ["undo"]})
        if req.route == Route.DIAGNOSTIC:
            state = self.n_diagnostic({"run_id": tc.turn.run_id, "request": req.model_dump(mode="json")})
        else:
            rows, compiled = self.execute(tc, req, "undo")
            rows = self.disclose(tc, rows, compiled, req)
            state = {"answer": self.answer_for(tc, req, rows, None)}
        return {"request": req.model_dump(mode="json"), "answer": state["answer"]}

    def cancel(self, run_id: str, owner: str) -> bool:
        log = self.runs.get(run_id)
        if log is None or log.owner != owner:
            return False
        log.cancelled = True
        self.executor.cancel(run_id)
        return True


def _period_label(start: date, end: date | None, gran: str = "quarter") -> str:
    if gran == "month":
        return start.strftime("%b %Y")
    if gran == "day":
        return start.isoformat()
    y, q = cal.quarter_of(start)
    return f"Q{q} {y}"


def _metric_name(m) -> str:
    return {"net_card_revenue": "net card revenue", "delinquency_rate": "delinquency rate",
            "fraud_loss": "fraud loss"}.get(m.metric_id, m.metric_id.replace("_", " "))


def _scope_text(req: AnalyticalRequest) -> str:
    bits = []
    for f in sorted(req.filters, key=lambda f: (f.op == FilterOp.NOT_IN, f.dimension != "state_code")):
        vals = ", ".join(f.values)
        bits.append(f"{'excluding ' if f.op == FilterOp.NOT_IN else ''}{vals}")
    return " · ".join(bits) if bits else "All authorized data:"


def _context_chips(req: AnalyticalRequest) -> list[dict]:
    chips = [{"kind": "metric", "label": req.metric_id, "removable": False},
             {"kind": "period", "label": f"{req.start} to {req.end_exclusive}", "removable": False}]
    if req.comparison:
        chips.append({"kind": "comparison", "label": f"vs {req.comparison.start}", "removable": True})
    for f in req.filters:
        chips.append({"kind": "filter", "dimension": f.dimension, "op": f.op.value, "values": list(f.values),
                      "label": f"{'Exclude ' if f.op == FilterOp.NOT_IN else ''}{', '.join(f.values)}",
                      "removable": True})
    for d in req.dimensions:
        chips.append({"kind": "group_by", "label": f"by {LABELS.get(d, d)}", "removable": True})
    chips.append({"kind": "snapshot", "label": req.snapshot_id, "removable": False})
    return chips


def _jsonable(rows: list[dict]) -> list[dict]:
    out = []
    for r in rows:
        o = {}
        for k, v in r.items():
            if isinstance(v, Decimal):
                o[k] = str(v)
            elif isinstance(v, date):
                o[k] = v.isoformat()
            else:
                o[k] = v
        out.append(o)
    return out
