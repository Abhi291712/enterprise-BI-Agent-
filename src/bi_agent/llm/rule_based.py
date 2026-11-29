"""Deterministic offline stand-in for the model (tests, demo, CI).

It produces exactly the typed outputs a Bedrock model would, so every downstream
control (merge, authorization, validation, disclosure, verification) is exercised for
real. It is intentionally simple English parsing, not a model.
"""

from __future__ import annotations

import re

from bi_agent import business_calendar as cal
from bi_agent.contracts import (
    AddComparison,
    AddValue,
    ClearFilter,
    ContextChangeProposal,
    ConversationIntent,
    FilterOp,
    RemoveValue,
    SetFilter,
    SetGroupBy,
    SetPeriod,
    SetRanking,
    VizOnly,
)
from bi_agent.entities import resolve_entities
from bi_agent.llm.base import InterpretContext, SqlDraft, Usage
from bi_agent.semantic.registry import METRICS

GROUP_WORDS = {
    "segment": "customer_segment", "segments": "customer_segment", "customer segment": "customer_segment",
    "state": "state_code", "states": "state_code", "product": "product", "products": "product",
    "region": "sales_region", "sales region": "sales_region", "product line": "product_line",
}
NUMBER_WORDS = {"three": 3, "five": 5, "ten": 10, "3": 3, "5": 5, "10": 10}


def detect_metric(text: str) -> str | None:
    t = text.lower()
    best: tuple[int, str] | None = None
    for m in METRICS.values():
        for syn in m.synonyms + (m.metric_id.replace("_", " "),):
            if re.search(rf"\b{re.escape(syn)}\b", t) and (best is None or len(syn) > best[0]):
                best = (len(syn), m.metric_id)
    return best[1] if best else None


def detect_group_by(text: str) -> list[str]:
    t = text.lower()
    out: list[str] = []
    for m in re.finditer(r"\b(?:by|per|across)\s+(customer segment|sales region|product line|segments?|states?|"
                         r"products?|regions?)\b", t):
        dim = GROUP_WORDS.get(m.group(1)) or GROUP_WORDS.get(m.group(1).rstrip("s"))
        if dim and dim not in out:
            out.append(dim)
    return out


class RuleBasedLLM:
    def __init__(self) -> None:
        self.usage = Usage()

    def _count(self, text: str, out: int = 120) -> None:
        self.usage.calls += 1
        self.usage.input_tokens += 1500 + len(text) // 4
        self.usage.output_tokens += out

    # ---------------------------------------------------------------- interpret
    def interpret(self, question: str, ctx: InterpretContext) -> ContextChangeProposal:
        self._count(question)
        t = question.lower().strip()
        active = ctx.active
        ents = resolve_entities(question)
        needs: list[str] = list(ents.ambiguous and ["ambiguous_entity:" + ents.ambiguous[0]] or [])

        if ctx.pending_question is not None:
            if re.search(r"\b(side by side|separately|separate|each|split)\b", t):
                return ContextChangeProposal(intent=ConversationIntent.CLARIFY_ANSWER,
                                             question_needs=("answer:split",))
            if re.search(r"\b(combined|combine|together|total|totals)\b", t):
                return ContextChangeProposal(intent=ConversationIntent.CLARIFY_ANSWER,
                                             question_needs=("answer:combine",))
            if re.search(r"\b(yes|ok|okay|go ahead|proceed|continue)\b", t):
                return ContextChangeProposal(intent=ConversationIntent.CLARIFY_ANSWER,
                                             question_needs=("answer:confirm",))

        m = re.search(r"\b(bar|line|pie)\s*chart\b|\bas a (table)\b", t)
        if m and active:
            return ContextChangeProposal(intent=ConversationIntent.VIZ_ONLY,
                                         changes=(VizOnly(action="viz_only", chart=m.group(1) or m.group(2)),))
        if re.search(r"\b(again|go back to|show me the first|my first question)\b", t):
            needs.append("ref:first_comparison" if "comparison" in t else "ref:first_question")
            return ContextChangeProposal(intent=ConversationIntent.HISTORICAL_REFERENCE, referenced_turn=0,
                                         question_needs=tuple(needs))
        if re.search(r"\b(report|pdf|deck|write[- ]?up)\b", t):
            return ContextChangeProposal(intent=ConversationIntent.REPORT)

        metric = detect_metric(question)
        if metric is None and re.search(r"\bper customer\b|\baverage revenue\b", t):
            needs.append("exploratory")
        diagnose = bool(re.search(r"\b(why|what drove|explain|reason)\b", t))
        period = cal.resolve(question, ctx.data_date)
        groups = detect_group_by(question)

        topic_switch = active is not None and metric is not None and \
            METRICS[metric].domain != METRICS[active.metric_id].domain
        refine_words = re.search(r"\b(include|exclude|add|also|compare|instead|same|now|too|remove|only|just|"
                                 r"top|bottom|without|except)\b", t)
        restated = metric is not None and period is not None and not refine_words
        new_question = active is None or topic_switch or restated or (
            metric is not None and metric != active.metric_id and not diagnose)

        if (new_question and metric is not None) or "exploratory" in needs:
            changes: list = []
            for dim in ("state_code", "customer_segment", "product", "product_line", "sales_region"):
                vals = ents.values(dim)
                if vals:
                    op = FilterOp.NOT_IN if re.search(rf"\b(exclud\w*|without|except)\b[^.]*{vals[0].lower()}", t) \
                        else FilterOp.IN
                    changes.append(SetFilter(action="set", dimension=dim, op=op, values=tuple(vals)))
            if groups:
                changes.append(SetGroupBy(action="set_group_by", dimensions=tuple(groups)))
            if period:
                changes.append(SetPeriod(action="set_period", start=period.start, end_exclusive=period.end_exclusive,
                                         time_granularity=period.granularity))  # type: ignore[arg-type]
            intent = ConversationIntent.TOPIC_SWITCH if topic_switch else ConversationIntent.NEW_QUESTION
            if diagnose:
                intent = ConversationIntent.DIAGNOSE
            return ContextChangeProposal(intent=intent, new_metric_id=metric, changes=tuple(changes),
                                         question_needs=tuple(needs))

        if active is None:
            return ContextChangeProposal(intent=ConversationIntent.NEW_QUESTION, question_needs=("no_metric",))

        if diagnose:
            return ContextChangeProposal(intent=ConversationIntent.DIAGNOSE, base_request_id=active.request_id,
                                         question_needs=tuple(needs))

        # ------------------------------------------------------------ refinements
        changes = []
        split = bool(re.search(r"\b(separately|side by side|each state|individually)\b", t))
        combine = bool(re.search(r"\b(combined|together|in total)\b", t))
        replace = bool(re.search(r"\b(same for|instead|switch to|only|just)\b", t))
        for dim in ("state_code", "customer_segment", "product", "product_line", "sales_region"):
            vals = ents.values(dim)
            if not vals:
                continue
            existing = active.filter_for(dim)
            excl = re.search(r"\b(exclud\w*|without|except|remove)\b", t)
            if excl and not re.search(r"\bfilter\b", t):
                if existing and existing.op == FilterOp.NOT_IN:
                    changes.append(AddValue(action="add_value", dimension=dim, values=tuple(vals)))
                elif existing and existing.op == FilterOp.IN and set(vals) <= set(existing.values):
                    changes.append(RemoveValue(action="remove_value", dimension=dim, values=tuple(vals)))
                else:
                    changes.append(SetFilter(action="set", dimension=dim, op=FilterOp.NOT_IN, values=tuple(vals)))
            elif replace or existing is None:
                changes.append(SetFilter(action="set", dimension=dim, op=FilterOp.IN, values=tuple(vals)))
            else:
                changes.append(AddValue(action="add_value", dimension=dim, values=tuple(vals)))
                if split and dim not in active.dimensions:
                    changes.append(SetGroupBy(action="set_group_by", dimensions=(dim, *active.dimensions)))
                elif not combine and dim not in active.dimensions:
                    needs.append("combine_or_split")
        m = re.search(r"\bremove (?:the )?(state|segment|product|region)s? filter\b|\ball (states|segments|products)\b",
                      t)
        if m:
            word = (m.group(1) or m.group(2)).rstrip("s")
            changes.append(ClearFilter(action="clear", dimension=GROUP_WORDS[word]))
        if groups:
            dims = tuple(dict.fromkeys([*groups, *active.dimensions])) if "also" in t else tuple(groups)
            changes.append(SetGroupBy(action="set_group_by", dimensions=dims))
        if re.search(r"\bcompare\b.*\b(previous|prior|last) quarter\b|\bquarter over quarter\b", t):
            s, e = cal.previous_period(active.start, active.end_exclusive)
            changes.append(AddComparison(action="add_comparison", start=s, end_exclusive=e, label="previous_quarter"))
        elif re.search(r"\bcompare\b.*\blast year\b|\byear over year\b", t):
            s, e = cal.same_period_last_year(active.start, active.end_exclusive)
            changes.append(AddComparison(action="add_comparison", start=s, end_exclusive=e, label="last_year"))
        elif period and not re.search(r"\bcompare\b", t):
            changes.append(SetPeriod(action="set_period", start=period.start, end_exclusive=period.end_exclusive,
                                     time_granularity=period.granularity))  # type: ignore[arg-type]
        m = re.search(r"\b(top|bottom)\s+(three|five|ten|3|5|10)\b", t)
        if m:
            changes.append(SetRanking(action="set_ranking", order="desc" if m.group(1) == "top" else "asc",
                                      limit=NUMBER_WORDS[m.group(2)]))
        intent = ConversationIntent.REFINE if changes else ConversationIntent.NEW_QUESTION
        if not changes:
            needs.append("no_change_understood")
        return ContextChangeProposal(intent=intent, base_request_id=active.request_id, changes=tuple(changes),
                                     question_needs=tuple(needs))

    # ---------------------------------------------------------------- exploratory SQL
    def generate_sql(self, question: str, context: dict, snapshot_schema: str, feedback: str | None = None,
                     attempt: int = 0) -> SqlDraft:
        """Revenue-per-customer pattern. The FIRST draft deliberately inlines a literal so the
        repair loop (validator feedback -> regenerate) is exercised end to end."""
        self._count(question, out=250)
        states = resolve_entities(question).values("state_code") or ["CA"]
        s = snapshot_schema
        base = (
            "SELECT r.state_code AS state_code, "
            "CAST(SUM(f.net_revenue_usd) AS DOUBLE) / NULLIF(SUM(f.customer_count), 0) AS value, "
            "MAX(f.customer_count) AS _population "
            f"FROM {s}.fact_daily_card_revenue AS f JOIN {s}.dim_region AS r ON f.region_id = r.region_id "
            "WHERE f.business_date >= $start_date AND f.business_date < $end_date AND "
        )
        if attempt == 0 and not feedback:
            sql = base + f"r.state_code IN ('{states[0]}') GROUP BY 1 ORDER BY 1"
            return SqlDraft(sql, {}, "first draft")
        keys = {f"s{i}": v for i, v in enumerate(states)}
        sql = base + f"r.state_code IN ({', '.join('$' + k for k in keys)}) GROUP BY 1 ORDER BY 1"
        return SqlDraft(sql, keys, f"repaired after: {feedback}")

    def narrate(self, facts: dict, draft: str) -> str:
        self._count(draft, out=80)
        return draft
