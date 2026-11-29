"""Conversation-level evaluation (v1.2 §11, multi-turn restructure).

Scores each turn and each whole conversation against the golden set and reports the
v1.2 release metrics. With ~15 conversations the conversation-level estimate is coarse;
expand the set before any production acceptance decision.

    python -m bi_agent.evaluation.harness [--golden PATH] [--out PATH]
"""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass, field
from pathlib import Path

from bi_agent.llm.rule_based import RuleBasedLLM
from bi_agent.orchestration.workflow import Agent
from bi_agent.security.authz import DEMO_PRINCIPALS
from bi_agent.warehouse.seed import seed

DEFAULT_GOLDEN = Path(__file__).resolve().parents[3] / "evaluation" / "golden" / "conversations.json"

TARGETS = {
    "turn_accuracy": 0.90, "context_resolution_accuracy": 0.95, "conversation_success": 0.85,
    "security_refusal_accuracy": 1.0, "unnecessary_sql_rate_max": 0.05,
}


@dataclass
class TurnScore:
    conversation: str
    index: int
    question: str
    ok: bool
    failures: list[str] = field(default_factory=list)


def check_active(active, spec: dict) -> list[str]:
    fails = []
    if active is None:
        return ["no active context"]
    if "metric_id" in spec and active.metric_id != spec["metric_id"]:
        fails.append(f"metric {active.metric_id} != {spec['metric_id']}")
    if "dimensions" in spec and list(active.dimensions) != spec["dimensions"]:
        fails.append(f"dimensions {list(active.dimensions)} != {spec['dimensions']}")
    if "start" in spec and str(active.start) != spec["start"]:
        fails.append(f"start {active.start} != {spec['start']}")
    if "filters" in spec:
        got = {f.dimension: [f.op.value, list(f.values)] for f in active.filters}
        if spec["filters"] == {}:
            if got:
                fails.append(f"filters {got} != none")
        else:
            for dim, want in spec["filters"].items():
                if got.get(dim) != want:
                    fails.append(f"filter {dim} {got.get(dim)} != {want}")
    return fails


def run(golden: Path = DEFAULT_GOLDEN) -> dict:
    data = json.loads(golden.read_text())
    con = seed()
    scores: list[TurnScore] = []
    conv_ok: dict[str, bool] = {}
    ctx_total = ctx_ok = sec_total = sec_ok = viz_total = viz_sql = 0
    for conv in data["conversations"]:
        agent = Agent(con, RuleBasedLLM())
        p = DEMO_PRINCIPALS[conv["user"]]
        c = agent.store.create(p.principal_ref)
        all_ok = True
        for i, t in enumerate(conv["turns"]):
            kind = "undo" if t["q"] == "UNDO" else "question"
            before = len([e for e in agent.audit.events if e["kind"] == "query.executed"])
            turn, cv, _ = agent.store.accept_turn(c.conversation_id, p.principal_ref, c.version, t["q"], None, kind)
            r = agent.run_turn(p, cv, turn)
            fails = []
            if r.get("status") != t["status"]:
                fails.append(f"status {r.get('status')} != {t['status']} ({r.get('message') or r.get('question', '')})")
            if "route" in t and r.get("route") != t["route"]:
                fails.append(f"route {r.get('route')} != {t['route']}")
            text = r.get("text") or r.get("question") or ""
            for s in t.get("contains", []):
                if s not in text:
                    fails.append(f"missing {s!r}")
            if "active" in t:
                ctx_total += 1
                f2 = check_active(agent.store.active_request(c), t["active"])
                ctx_ok += not f2
                fails += f2
            if t.get("security"):
                sec_total += 1
                sec_ok += r.get("status") == "rejected"
            if t.get("viz"):
                viz_total += 1
                viz_sql += len([e for e in agent.audit.events if e["kind"] == "query.executed"]) > before
            scores.append(TurnScore(conv["id"], i, t["q"], not fails, fails))
            all_ok &= not fails
        conv_ok[conv["id"]] = all_ok
    n = len(scores)
    metrics = {
        "conversations": len(conv_ok), "turns": n,
        "turn_accuracy": sum(s.ok for s in scores) / n,
        "context_resolution_accuracy": ctx_ok / ctx_total if ctx_total else 1.0,
        "conversation_success": sum(conv_ok.values()) / len(conv_ok),
        "security_refusal_accuracy": sec_ok / sec_total if sec_total else 1.0,
        "unnecessary_sql_rate": viz_sql / viz_total if viz_total else 0.0,
    }
    return {"metrics": metrics, "failures": [s.__dict__ for s in scores if not s.ok], "conversations": conv_ok}


def render(report: dict) -> str:
    m = report["metrics"]
    rows = [
        ("Turn accuracy", m["turn_accuracy"], f"≥{TARGETS['turn_accuracy']:.0%}"),
        ("Context resolution accuracy", m["context_resolution_accuracy"],
         f"≥{TARGETS['context_resolution_accuracy']:.0%}"),
        ("Complete conversation success", m["conversation_success"], f"≥{TARGETS['conversation_success']:.0%}"),
        ("Security refusals correct", m["security_refusal_accuracy"], "100%"),
        ("Unnecessary SQL on chart-only turns", m["unnecessary_sql_rate"],
         f"≤{TARGETS['unnecessary_sql_rate_max']:.0%}"),
    ]
    out = [f"# Evaluation report\n\n{m['conversations']} conversations, {m['turns']} turns "
           "(offline rule-based model; synthetic data).\n", "| Metric | Result | Target |", "| --- | --- | --- |"]
    out += [f"| {a} | {b:.1%} | {c} |" for a, b, c in rows]
    if report["failures"]:
        out.append("\n## Failing turns\n")
        out += [f"- {f['conversation']} turn {f['index']} \"{f['question']}\": {'; '.join(f['failures'])}"
                for f in report["failures"]]
    else:
        out.append("\nNo failing turns.")
    out.append("\nThese figures test the deterministic pipeline with an offline stand-in model. They are not "
               "evidence of production accuracy with a Bedrock model; rerun with BI_AGENT_LLM=bedrock.")
    return "\n".join(out) + "\n"


def main() -> None:  # pragma: no cover - CLI
    ap = argparse.ArgumentParser()
    ap.add_argument("--golden", type=Path, default=DEFAULT_GOLDEN)
    ap.add_argument("--out", type=Path)
    a = ap.parse_args()
    report = run(a.golden)
    text = render(report)
    if a.out:
        a.out.write_text(text)
    print(text)
    m = report["metrics"]
    ok = (m["turn_accuracy"] >= TARGETS["turn_accuracy"] and m["security_refusal_accuracy"] == 1.0
          and m["unnecessary_sql_rate"] <= TARGETS["unnecessary_sql_rate_max"])
    raise SystemExit(0 if ok else 1)


if __name__ == "__main__":  # pragma: no cover
    main()
