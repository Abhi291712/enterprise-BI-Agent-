"""Executor HTTP service: private, authenticated service-to-service API.

Two independent credentials are required on every data call:
- `X-Service-Auth`: proves the caller is the API service (stand-in for SigV4 / mTLS between
  ECS tasks). Without it the request is rejected before anything else.
- `Authorization: Bearer <executor token>`: the user's delegated, run-bound token from the IdP.

Request bodies forbid unknown fields, so a caller cannot smuggle a `principal`, role or
snapshot override; identity comes only from the verified token.
"""

from __future__ import annotations

import hmac
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from bi_agent.config import secret as config_secret
from bi_agent.contracts import AnalyticalRequest
from bi_agent.executor import QueryCancelled, QueryTimeout
from bi_agent.executor_service.core import ExecResult, ExecutorCore, ExecutorError


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CertifiedIn(Strict):
    request: AnalyticalRequest
    logical_id: str = Field(max_length=120)
    run_id: str = Field(max_length=80)


class SqlIn(Strict):
    sql: str = Field(max_length=20_000)
    params: dict[str, Any] = {}
    snapshot_id: str = Field(max_length=40)
    logical_id: str = Field(max_length=120)
    run_id: str = Field(max_length=80)


class CancelIn(Strict):
    run_id: str = Field(max_length=80)


def _plain(v: Any) -> Any:
    if isinstance(v, Decimal):
        return str(v)  # money stays exact on the wire; never float
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    return v


def result_json(r: ExecResult) -> dict:
    rows = [{k: _plain(v) for k, v in row.items()} for row in r.rows]
    return {"query_id": r.query_id, "snapshot_id": r.snapshot_id, "columns": r.columns, "rows": rows,
            "sql_hash": r.sql_hash, "notes": r.notes, "replayed": r.replayed, "cached": r.cached}


def create_executor_app(core: ExecutorCore, service_secret: str | None = None) -> FastAPI:
    secret = service_secret or config_secret("BI_AGENT_EXECUTOR_SERVICE_SECRET")
    if not secret:
        raise RuntimeError("BI_AGENT_EXECUTOR_SERVICE_SECRET must be set")
    app = FastAPI(title="BI agent SQL executor", version="1.2.2")
    app.state.core = core

    def service_auth(x_service_auth: str | None = Header(None, alias="X-Service-Auth")) -> None:
        if not x_service_auth or not hmac.compare_digest(x_service_auth, secret):
            core.audit.record("service.rejected", "unknown")
            raise HTTPException(401, "service authentication required")

    def bearer(authorization: str | None = Header(None)) -> str:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(401, "user token required")
        return authorization[7:]

    @app.exception_handler(ExecutorError)
    def _err(_: Request, e: ExecutorError):
        return JSONResponse(status_code=e.status, content={"detail": str(e)})

    @app.exception_handler(QueryTimeout)
    def _timeout(_: Request, e: QueryTimeout):
        return JSONResponse(status_code=504, content={"detail": str(e)})

    @app.exception_handler(QueryCancelled)
    def _cancelled(_: Request, e: QueryCancelled):
        return JSONResponse(status_code=499, content={"detail": str(e)})

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    @app.get("/v1/snapshots", dependencies=[Depends(service_auth)])
    def snapshots() -> dict:
        return core.snapshots()

    @app.get("/v1/snapshots/{snapshot_id}", dependencies=[Depends(service_auth)])
    def snapshot(snapshot_id: str) -> dict:
        return core.snapshot_info(snapshot_id)

    @app.get("/v1/whoami", dependencies=[Depends(service_auth)])
    def whoami(token: str = Depends(bearer)) -> dict:
        return core.whoami(token)

    @app.post("/v1/execute/certified", dependencies=[Depends(service_auth)])
    def certified(body: CertifiedIn, token: str = Depends(bearer)) -> dict:
        return result_json(core.execute_certified(token, body.request, body.logical_id, body.run_id))

    @app.post("/v1/execute/sql", dependencies=[Depends(service_auth)])
    def sql(body: SqlIn, token: str = Depends(bearer)) -> dict:
        return result_json(core.execute_sql(token, body.sql, body.params, body.snapshot_id, body.logical_id,
                                            body.run_id))

    @app.post("/v1/cancel", dependencies=[Depends(service_auth)])
    def cancel(body: CancelIn, token: str = Depends(bearer)) -> dict:
        return {"cancelled": core.cancel(token, body.run_id)}

    return app
