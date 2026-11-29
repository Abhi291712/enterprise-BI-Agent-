"""FastAPI service: the v1.2 API and execution contract (§14).

Authentication here is a demo header (`X-User: cfo`) mapped to fixed principals. In
AWS the API verifies the enterprise IdP token and exchanges it through IAM Identity
Center (trusted identity propagation); nothing in the request body can change identity.

Rules enforced on every endpoint: ownership of conversations, runs, results and
reports; current permissions; `Idempotency-Key` + `conversation_version` on every
state-changing turn (questions, clarification answers, undo); 409 on stale versions.
"""

from __future__ import annotations

import asyncio
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field
from sse_starlette.sse import EventSourceResponse

from bi_agent.conversation.store import Forbidden, NotFound, TurnStatus, VersionConflict
from bi_agent.feedback.loop import FeedbackLoop, ReviewError
from bi_agent.llm.rule_based import RuleBasedLLM
from bi_agent.orchestration.workflow import Agent
from bi_agent.reports import ReportError, ReportService
from bi_agent.security.authz import DEMO_PRINCIPALS, Principal
from bi_agent.semantic.compiler import snapshot_schema
from bi_agent.warehouse.seed import seed


class TurnIn(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    conversation_version: int


class VersionIn(BaseModel):
    conversation_version: int


class ResumeIn(BaseModel):
    answer: str = Field(min_length=1, max_length=500)
    conversation_version: int


class FeedbackIn(BaseModel):
    turn_id: str
    rating: int
    comment: str = ""
    corrected_question: str | None = None
    corrected_sql: str | None = None


class ReviewIn(BaseModel):
    approve: bool
    note: str = ""


class ReportIn(BaseModel):
    result_ids: list[str] = Field(min_length=1, max_length=10)
    title: str = Field(default="Executive analytics report", max_length=200)


class DecisionIn(BaseModel):
    approve: bool
    note: str = ""


def create_app(agent: Agent | None = None, sync: bool | None = None) -> FastAPI:
    if agent is None:
        db = os.environ.get("BI_AGENT_DB")
        if db and Path(db).exists():
            import duckdb
            con = duckdb.connect(db, read_only=True)
        else:
            con = seed(db or ":memory:")
        llm = RuleBasedLLM()
        if os.environ.get("BI_AGENT_LLM") == "bedrock":  # pragma: no cover - needs AWS
            from bi_agent.llm.bedrock import BedrockLLM
            llm = BedrockLLM()
        agent = Agent(con, llm)
    run_sync = sync if sync is not None else os.environ.get("BI_AGENT_SYNC") == "1"
    pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="bi-run")
    feedback = FeedbackLoop(agent.retriever)
    reports = ReportService(agent.store)
    app = FastAPI(title="Enterprise BI Agent", version="1.2.0")
    app.state.agent, app.state.feedback, app.state.reports = agent, feedback, reports

    def principal(x_user: str = Header(..., alias="X-User")) -> Principal:
        p = DEMO_PRINCIPALS.get(x_user)
        if p is None:
            raise HTTPException(401, "unknown user")
        return p

    def need_key(key: str | None) -> str:
        if not key:
            raise HTTPException(400, "Idempotency-Key header is required")
        return key

    def owned_run(run_id: str, p: Principal):
        log = agent.runs.get(run_id)
        if log is None or log.owner != p.principal_ref:
            raise HTTPException(404, "run not found")  # 404, not 403: run ids reveal nothing
        return log

    def submit(p: Principal, conversation_id: str, version: int, question: str, key: str, kind: str) -> JSONResponse:
        try:
            turn, conv, replayed = agent.store.accept_turn(conversation_id, p.principal_ref, version, question, key,
                                                           kind=kind)
        except VersionConflict as e:
            return JSONResponse(status_code=409, content={"error": "version_conflict",
                                                          "conversation_version": e.current})
        except NotFound:
            raise HTTPException(404, "conversation not found")
        except Forbidden:
            raise HTTPException(404, "conversation not found")
        body = {"turn_id": turn.turn_id, "run_id": turn.run_id, "conversation_version": conv.version,
                "replayed": replayed}
        if replayed:
            return JSONResponse(status_code=200, content=body)
        agent.start_run(p, conv, turn)
        if run_sync:
            agent.run_turn(p, conv, turn)
        else:
            pool.submit(agent.run_turn, p, conv, turn)
        return JSONResponse(status_code=202, content=body)

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok", "snapshot": agent.executor.latest_snapshot()}

    @app.post("/v1/conversations", status_code=201)
    def create_conversation(p: Principal = Depends(principal)) -> dict:
        c = agent.store.create(p.principal_ref)
        agent.audit.record("conversation.created", p.principal_ref, conversation_id=c.conversation_id)
        return {"conversation_id": c.conversation_id, "conversation_version": c.version}

    @app.get("/v1/conversations/{conversation_id}")
    def get_conversation(conversation_id: str, p: Principal = Depends(principal)) -> dict:
        try:
            c = agent.store.get(conversation_id, p.principal_ref)
        except (NotFound, Forbidden):
            raise HTTPException(404, "conversation not found")
        active = agent.store.active_request(c)
        from bi_agent.orchestration.workflow import _context_chips
        return {
            "conversation_id": c.conversation_id, "conversation_version": c.version,
            "pending_question": c.pending_question,
            "active_context": _context_chips(active) if active else [],
            "turns": [{"turn_id": t.turn_id, "index": t.index, "kind": t.kind, "question": t.question,
                       "status": t.status.value, "run_id": t.run_id, "result_id": t.result_id,
                       "text": (t.answer or {}).get("text")} for t in c.turns],
        }

    @app.post("/v1/conversations/{conversation_id}/turns")
    def post_turn(conversation_id: str, body: TurnIn, p: Principal = Depends(principal),
                  idempotency_key: str | None = Header(None, alias="Idempotency-Key")):
        return submit(p, conversation_id, body.conversation_version, body.question, need_key(idempotency_key),
                      "question")

    @app.post("/v1/conversations/{conversation_id}/undo")
    def undo(conversation_id: str, body: VersionIn, p: Principal = Depends(principal),
             idempotency_key: str | None = Header(None, alias="Idempotency-Key")):
        return submit(p, conversation_id, body.conversation_version, "UNDO", need_key(idempotency_key), "undo")

    @app.get("/v1/runs/{run_id}")
    def get_run(run_id: str, p: Principal = Depends(principal)) -> dict:
        log = owned_run(run_id, p)
        final = next((e for e in reversed(log.events) if e["event"] in
                      ("response.completed", "workflow.failed", "workflow.cancelled", "clarification.required")), None)
        return {"run_id": run_id, "status": log.status, "result": final["data"] if final else None,
                "last_event_id": log.events[-1]["id"] if log.events else 0}

    @app.get("/v1/runs/{run_id}/events")
    async def run_events(run_id: str, request: Request, p: Principal = Depends(principal),
                         last_event_id: str | None = Header(None, alias="Last-Event-ID")):
        log = owned_run(run_id, p)
        start = int(last_event_id) if last_event_id and last_event_id.isdigit() else 0

        async def gen():
            last = start
            while True:
                if await request.is_disconnected():
                    break
                events = await asyncio.to_thread(log.wait, last, 15.0)
                for e in events:
                    last = e["id"]
                    yield {"id": str(e["id"]), "event": e["event"], "data": json.dumps(e["data"], default=str)}
                if log.done and not log.after(last):
                    break

        return EventSourceResponse(gen())

    @app.post("/v1/runs/{run_id}/resume")
    def resume(run_id: str, body: ResumeIn, p: Principal = Depends(principal),
               idempotency_key: str | None = Header(None, alias="Idempotency-Key")):
        log = owned_run(run_id, p)
        if log.status != "clarification":
            raise HTTPException(409, "this run is not waiting for an answer")
        conv = next((c for c in agent.store.conversations.values()
                     if any(t.run_id == run_id for t in c.turns)), None)
        if conv is None or conv.owner != p.principal_ref:
            raise HTTPException(404, "run not found")
        turn = next(t for t in conv.turns if t.run_id == run_id)
        if conv.pending_turn_id != turn.turn_id:
            raise HTTPException(409, "that question was superseded by a newer turn")
        return submit(p, conv.conversation_id, body.conversation_version, body.answer, need_key(idempotency_key),
                      "question")

    @app.post("/v1/runs/{run_id}/cancel")
    def cancel(run_id: str, p: Principal = Depends(principal)) -> dict:
        owned_run(run_id, p)
        return {"run_id": run_id, "cancel_requested": agent.cancel(run_id, p.principal_ref)}

    @app.delete("/v1/conversations/{conversation_id}", status_code=204)
    def delete_conversation(conversation_id: str, p: Principal = Depends(principal)):
        try:
            agent.store.delete(conversation_id, p.principal_ref)
        except (NotFound, Forbidden):
            raise HTTPException(404, "conversation not found")
        agent.audit.record("conversation.deleted", p.principal_ref, conversation_id=conversation_id)
        return None

    @app.post("/v1/feedback", status_code=201)
    def post_feedback(body: FeedbackIn, p: Principal = Depends(principal)) -> dict:
        turn = None
        for c in agent.store.conversations.values():
            if c.owner == p.principal_ref and not c.deleted:
                turn = next((t for t in c.turns if t.turn_id == body.turn_id), None)
                if turn:
                    break
        if turn is None or turn.status != TurnStatus.SUCCEEDED:
            raise HTTPException(404, "turn not found")
        ev = (turn.answer or {}).get("evidence", {})
        evidence = {**ev, "request_id": turn.request_id, "result_id": turn.result_id,
                    "snapshot_schema": snapshot_schema(ev["snapshot_id"]) if ev.get("snapshot_id") else ""}
        try:
            fb = feedback.submit(body.turn_id, p.principal_ref, body.rating, body.comment, evidence,
                                 body.corrected_question, body.corrected_sql)
        except ReviewError as e:
            raise HTTPException(422, str(e))
        agent.audit.record("feedback.submitted", p.principal_ref, feedback_id=fb.feedback_id, turn_id=body.turn_id)
        return {"feedback_id": fb.feedback_id, "state": fb.state.value}

    @app.post("/v1/feedback/{feedback_id}/review")
    def review_feedback(feedback_id: str, body: ReviewIn, p: Principal = Depends(principal)) -> dict:
        if not p.approver:
            raise HTTPException(403, "reviewer role required")
        try:
            fb = feedback.review(feedback_id, p.principal_ref, body.approve, body.note)
        except KeyError:
            raise HTTPException(404, "feedback not found")
        except ReviewError as e:
            raise HTTPException(422, str(e))
        return {"feedback_id": fb.feedback_id, "state": fb.state.value}

    @app.post("/v1/feedback/{feedback_id}/publish")
    def publish_feedback(feedback_id: str, p: Principal = Depends(principal)) -> dict:
        if not p.approver:
            raise HTTPException(403, "reviewer role required")
        try:
            fb = feedback.publish(feedback_id)
        except ReviewError as e:
            raise HTTPException(422, str(e))
        return {"feedback_id": fb.feedback_id, "state": fb.state.value, "doc_id": fb.published_doc_id}

    @app.post("/v1/reports", status_code=201)
    def create_report(body: ReportIn, p: Principal = Depends(principal)) -> dict:
        try:
            rep = reports.create(p, body.result_ids, body.title)
        except ReportError as e:
            raise HTTPException(403, str(e))
        agent.audit.record("report.created", p.principal_ref, report_id=rep.report_id, results=body.result_ids)
        return {"report_id": rep.report_id, "state": rep.state.value}

    @app.post("/v1/reports/{report_id}/approval")
    def approve_report(report_id: str, body: DecisionIn, p: Principal = Depends(principal)) -> dict:
        try:
            rep = reports.decide(p, report_id, body.approve, body.note)
        except KeyError:
            raise HTTPException(404, "report not found")
        except ReportError as e:
            raise HTTPException(403, str(e))
        agent.audit.record("report.decided", p.principal_ref, report_id=report_id, approved=body.approve)
        return {"report_id": rep.report_id, "state": rep.state.value, "approver": rep.approver}

    @app.get("/v1/reports/{report_id}", response_class=HTMLResponse)
    def get_report(report_id: str, p: Principal = Depends(principal)):
        try:
            return reports.fetch(p, report_id).html
        except KeyError:
            raise HTTPException(404, "report not found")
        except ReportError as e:
            raise HTTPException(403, str(e))

    return app

