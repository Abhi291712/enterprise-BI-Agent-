"""Amazon Bedrock adapter (Converse API with forced tool use for typed output).

Not exercised in CI (no AWS credentials there); the RuleBasedLLM implements the same
interface. Region and model ids come from configuration and must be on the bank's
approved list: no global cross-Region inference profiles for restricted data.
"""

from __future__ import annotations

import json
import os
import time

from bi_agent.contracts import AnalyticalRequest, ContextChangeProposal
from bi_agent.llm.base import InterpretContext, SqlDraft, Usage
from bi_agent.llm.prompts import INTERPRET_SYSTEM, NARRATE_SYSTEM, SQL_SYSTEM
from bi_agent.semantic.registry import DIMENSIONS, METRICS

APPROVED_MODEL_PREFIXES = ("anthropic.", "us.anthropic.", "amazon.nova", "us.amazon.nova")


class BedrockLLM:
    def __init__(self, interpret_model: str | None = None, sql_model: str | None = None,
                 region: str | None = None, max_retries: int = 3):
        import boto3  # optional dependency: pip install .[aws]

        self.region = region or os.environ.get("BI_AGENT_BEDROCK_REGION", "us-east-1")
        self.interpret_model = interpret_model or os.environ["BI_AGENT_INTERPRET_MODEL"]
        self.sql_model = sql_model or os.environ["BI_AGENT_SQL_MODEL"]
        for m in (self.interpret_model, self.sql_model):
            if m.startswith("global.") or not m.startswith(APPROVED_MODEL_PREFIXES):
                raise ValueError(f"model {m} is not on the approved residency list")
        self.client = boto3.client("bedrock-runtime", region_name=self.region)
        self.max_retries = max_retries
        self.usage = Usage()

    def _converse(self, model: str, system: str, user: str, tool: dict | None = None) -> dict:
        kwargs: dict = {"modelId": model, "system": [{"text": system}],
                        "messages": [{"role": "user", "content": [{"text": user}]}],
                        "inferenceConfig": {"maxTokens": 1500, "temperature": 0}}
        if tool:
            kwargs["toolConfig"] = {"tools": [{"toolSpec": tool}], "toolChoice": {"tool": {"name": tool["name"]}}}
        for attempt in range(self.max_retries):
            try:
                resp = self.client.converse(**kwargs)
                u = resp.get("usage", {})
                self.usage.calls += 1
                self.usage.input_tokens += u.get("inputTokens", 0)
                self.usage.output_tokens += u.get("outputTokens", 0)
                return resp
            except self.client.exceptions.ThrottlingException:
                time.sleep(min(8, 0.5 * 2 ** attempt))
        raise RuntimeError("Bedrock throttled after retries")

    def interpret(self, question: str, ctx: InterpretContext) -> ContextChangeProposal:
        system = INTERPRET_SYSTEM.format(
            metrics=", ".join(f"{m.metric_id} ({m.domain})" for m in METRICS.values()),
            dimensions=", ".join(DIMENSIONS), data_date=ctx.data_date.isoformat(),
            active=ctx.active.model_dump_json() if isinstance(ctx.active, AnalyticalRequest) else "null",
            recent=json.dumps(ctx.recent_questions[-5:]),
        )
        tool = {"name": "context_change", "description": "Typed context-change proposal",
                "inputSchema": {"json": ContextChangeProposal.model_json_schema()}}
        resp = self._converse(self.interpret_model, system, question, tool)
        for block in resp["output"]["message"]["content"]:
            if "toolUse" in block:
                return ContextChangeProposal.model_validate(block["toolUse"]["input"])
        raise ValueError("model returned no proposal")

    def generate_sql(self, question: str, context: dict, snapshot_schema: str, feedback: str | None = None,
                     attempt: int = 0) -> SqlDraft:
        ctx_text = "\n".join(d.text for d in context.get("docs", []) + context.get("joins", []))
        fb = f"Previous attempt failed validation: {feedback}" if feedback else ""
        tool = {"name": "sql", "description": "One SELECT and its bound parameters",
                "inputSchema": {"json": {"type": "object", "required": ["sql", "params"],
                                         "properties": {"sql": {"type": "string"}, "params": {"type": "object"}}}}}
        resp = self._converse(self.sql_model, SQL_SYSTEM.format(schema=snapshot_schema, context=ctx_text, feedback=fb),
                              question, tool)
        for block in resp["output"]["message"]["content"]:
            if "toolUse" in block:
                out = block["toolUse"]["input"]
                return SqlDraft(out["sql"], out.get("params", {}))
        raise ValueError("model returned no SQL")

    def narrate(self, facts: dict, draft: str) -> str:
        resp = self._converse(self.interpret_model, NARRATE_SYSTEM.format(facts=json.dumps(facts, default=str),
                                                                          draft=draft), "Rewrite.")
        return "".join(b.get("text", "") for b in resp["output"]["message"]["content"]).strip() or draft
