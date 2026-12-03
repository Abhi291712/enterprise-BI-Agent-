import { useEffect, useRef, useState, type FormEvent } from "react";
import { api, friendly } from "../api/client";
import type { Answer, Chip, Clarification, Me } from "../api/types";
import { AnswerCard } from "./AnswerCard";
import { ClarificationCard } from "./Clarification";
import { ContextChips } from "./ContextChips";
import { startersFor } from "./starters";
import { followRun } from "./useRun";

type Msg =
  | { kind: "user"; text: string }
  | { kind: "answer"; answer: Answer; turnId?: string }
  | { kind: "clarify"; c: Clarification; runId: string }
  | { kind: "refused"; text: string }
  | { kind: "error"; text: string };

const REFUSAL: Record<string, string> = {
  forbidden: "Not available to you",
  rejected: "Request not allowed",
  budget: "Query limit reached",
  timeout: "This took too long",
};

export function ChatPage({ me, onReportCreated }: { me: Me; onReportCreated: () => void }) {
  const [conv, setConv] = useState<{ id: string; version: number } | null>(null);
  const [msgs, setMsgs] = useState<Msg[]>([]);
  const [chips, setChips] = useState<Chip[]>([]);
  const [input, setInput] = useState("");
  const [busyRun, setBusyRun] = useState<string | null>(null);
  const [steps, setSteps] = useState<string[]>([]);
  const [pending, setPending] = useState<string | null>(null); // run waiting for a clarification answer
  const [basket, setBasket] = useState<string[]>([]);
  const [notice, setNotice] = useState<string | null>(null);
  const abort = useRef<AbortController | null>(null);
  const end = useRef<HTMLDivElement>(null);

  const started = useRef(false);
  useEffect(() => {
    if (started.current) return; // StrictMode runs effects twice in development
    started.current = true;
    api.createConversation().then((c) => setConv({ id: c.conversation_id, version: c.conversation_version }))
      .catch((e) => setMsgs([{ kind: "error", text: friendly(e) }]));
    return () => abort.current?.abort();
  }, []);
  useEffect(() => {
    end.current?.scrollIntoView?.({ behavior: "smooth" });
  }, [msgs, steps]);

  async function submit(kind: "ask" | "undo" | "resume", text: string) {
    if (!conv || busyRun) return;
    setNotice(null);
    if (kind !== "undo") setMsgs((m) => [...m, { kind: "user", text }]);
    else setMsgs((m) => [...m, { kind: "user", text: "Undo last change" }]);
    try {
      const started =
        kind === "undo" ? await api.undo(conv.id, conv.version)
          : kind === "resume" && pending ? await api.resume(pending, text, conv.version)
            : await api.ask(conv.id, text, conv.version);
      setPending(null);
      setBusyRun(started.run_id);
      setSteps([]);
      abort.current = new AbortController();
      const run = await followRun(started.run_id, (s) => setSteps((x) => (x.includes(s) ? x : [...x, s])),
        abort.current.signal);
      const r = run.result;
      if (run.status === "succeeded" && r?.text !== undefined && r.rows) {
        setMsgs((m) => [...m, { kind: "answer", answer: r as Answer, turnId: (r as { turn_id?: string }).turn_id }]);
        setChips(r.active_context ?? []);
      } else if (run.status === "clarification" && r?.question) {
        setMsgs((m) => [...m, { kind: "clarify", c: { question: r.question!, options: r.options ?? [] }, runId: run.run_id }]);
        setPending(run.run_id);
      } else if (run.status === "cancelled") {
        setMsgs((m) => [...m, { kind: "error", text: "Cancelled." }]);
      } else {
        const code = r?.code ?? run.status;
        setMsgs((m) => [...m, { kind: "refused", text: `${REFUSAL[code] ?? "Couldn't answer"}: ${r?.message ?? "please rephrase"}` }]);
      }
    } catch (e) {
      setMsgs((m) => [...m, { kind: "error", text: friendly(e) }]);
    } finally {
      // Refresh the conversation version BEFORE re-enabling input: a question sent with a stale
      // version is rejected with 409 (optimistic concurrency), which slow networks exposed.
      try {
        const c = await api.conversation(conv.id);
        setConv({ id: conv.id, version: c.conversation_version });
      } catch {
        /* next submit will surface any problem */
      }
      setBusyRun(null);
      setSteps([]);
    }
  }

  function onSubmit(e: FormEvent) {
    e.preventDefault();
    const q = input.trim();
    if (!q) return;
    setInput("");
    submit(pending ? "resume" : "ask", q);
  }

  async function createReport() {
    try {
      const r = await api.createReport(basket, `Analytics report (${new Date().toLocaleDateString()})`);
      setBasket([]);
      setNotice(`Report ${r.report_id} created. It needs approval from a second person before release.`);
      onReportCreated();
    } catch (e) {
      setNotice(friendly(e));
    }
  }

  return (
    <section className="chat">
      <ContextChips chips={chips} disabled={!!busyRun} onRemove={(q) => submit("ask", q)} onUndo={() => submit("undo", "")} />
      <div className="thread" aria-live="polite">
        {msgs.length === 0 && (
          <div className="starters">
            <p className="muted">Try one of these:</p>
            {startersFor(me).map((s) => (
              <button key={s} className="starter" onClick={() => submit("ask", s)} disabled={!conv || !!busyRun}>{s}</button>
            ))}
          </div>
        )}
        {msgs.map((m, i) => {
          switch (m.kind) {
            case "user":
              return <p key={i} className="bubble user">{m.text}</p>;
            case "answer":
              return (
                <AnswerCard key={i} answer={m.answer}
                  onReport={(id) => setBasket((b) => (b.includes(id) ? b : [...b, id]))}
                  onFeedback={m.turnId ? (r) => api.feedback(m.turnId!, r).catch(() => undefined) : undefined} />
              );
            case "clarify":
              return <ClarificationCard key={i} c={m.c} disabled={!!busyRun || pending !== m.runId}
                onPick={(o) => submit("resume", o)} />;
            case "refused":
              return <p key={i} className="banner warn" role="status">{m.text}</p>;
            case "error":
              return <p key={i} className="banner error" role="alert">{m.text}</p>;
          }
        })}
        {busyRun && (
          <div className="progress" role="status">
            <ol>{(steps.length ? steps : ["Working…"]).map((s) => <li key={s}>{s}</li>)}</ol>
            <button className="link" onClick={() => api.cancel(busyRun).catch(() => undefined)}>Cancel</button>
          </div>
        )}
        <div ref={end} />
      </div>
      {basket.length > 0 && (
        <div className="basket">
          {basket.length} result{basket.length > 1 ? "s" : ""} selected for a report
          <button onClick={createReport}>Create report</button>
          <button className="link" onClick={() => setBasket([])}>Clear</button>
        </div>
      )}
      {notice && <p className="banner info" role="status">{notice}</p>}
      <form className="ask" onSubmit={onSubmit}>
        <input
          aria-label="Your question"
          placeholder={pending ? "Answer the question above…" : "Ask about revenue, delinquency, fraud…"}
          value={input}
          onChange={(e) => setInput(e.target.value)}
          disabled={!conv || !!busyRun}
          maxLength={500}
        />
        <button type="submit" disabled={!conv || !!busyRun || !input.trim()}>Ask</button>
      </form>
    </section>
  );
}
