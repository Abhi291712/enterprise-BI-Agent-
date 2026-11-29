"""Run the v1.2 flagship conversation end to end: `bi-agent-demo` or `python -m bi_agent.demo`."""

from __future__ import annotations

import argparse
import textwrap

from bi_agent.identity.idp import DEMO_USERS
from bi_agent.stack import build_local

FLAGSHIP = [
    "Show credit card revenue in California for Q3 2026",
    "Compare it with the previous quarter",
    "Why did it decline?",
    "Break it down by customer segment",
    "Exclude premium customers",
    "Now do the same for Texas",
    "Include California",
    "side by side",
    "Make it a bar chart",
    "Show me the first comparison again",
    "Generate a PDF comparing both states",
]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--user", default="cfo", choices=sorted(DEMO_USERS))
    ap.add_argument("questions", nargs="*")
    a = ap.parse_args()
    stack = build_local()
    agent = stack.agent
    session = stack.session(a.user)  # IdP login -> executor resolves entitlements
    p = session.principal
    conv = agent.store.create(p.principal_ref)
    for q in a.questions or FLAGSHIP:
        turn, c, _ = agent.store.accept_turn(conv.conversation_id, p.principal_ref, conv.version, q, None,
                                            "undo" if q.upper() == "UNDO" else "question")
        r = agent.run_turn(session, c, turn)
        print(f"\n\033[1mYou:\033[0m {q}")
        body = r.get("text") or r.get("question") or r.get("message")
        print(textwrap.fill(f"[{r['status']}{' · ' + r['route'] if r.get('route') else ''}] {body}", 110))
        for n in r.get("notes", []):
            print(f"   note: {n}")
        if r.get("context_diff") and any(r["context_diff"][k] for k in ("added", "removed", "modified")):
            print(f"   context.changed: {r['context_diff']}")
    ex = stack.core.audit
    print(f"\nExecutor audit ledger: {len(ex.events)} events, chain valid = {ex.verify()}")


if __name__ == "__main__":
    main()
