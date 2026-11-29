"""Model-facing interface. Every model call returns a TYPED object or SQL text that
deterministic code validates; no model output is executed or shown unchecked.

Three calls on the typical exploratory path (v1.2 §04): interpret (intent + context
in ONE call), generate_sql, narrate. Certified requests use only `interpret`; their
narrative is a template filled with validated numbers.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Protocol

from bi_agent.contracts import AnalyticalRequest, ContextChangeProposal


@dataclass
class InterpretContext:
    data_date: date
    active: AnalyticalRequest | None
    recent_questions: list[str] = field(default_factory=list)
    summary: str = ""
    pending_question: str | None = None  # set when the user is answering a clarification


@dataclass
class SqlDraft:
    sql: str
    params: dict
    rationale: str = ""


@dataclass
class Usage:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0

    def add(self, other: "Usage") -> None:
        self.calls += other.calls
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens


class LLMClient(Protocol):
    usage: Usage

    def interpret(self, question: str, ctx: InterpretContext) -> ContextChangeProposal: ...

    def generate_sql(self, question: str, context: dict, snapshot_schema: str, feedback: str | None = None,
                     attempt: int = 0) -> SqlDraft: ...

    def narrate(self, facts: dict, draft: str) -> str: ...
