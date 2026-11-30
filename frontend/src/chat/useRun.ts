import { api } from "../api/client";
import { streamRunEvents } from "../api/sse";
import type { Run } from "../api/types";

export const STEP_LABEL: Record<string, string> = {
  "turn.accepted": "Question received",
  "context.resolved": "Understood your question",
  "query.running": "Running governed query",
  "query.completed": "Query finished",
  "insight.generated": "Writing the answer",
  "clarification.required": "Needs a quick clarification",
  "response.completed": "Done",
};

const TERMINAL = new Set(["succeeded", "failed", "cancelled", "clarification", "rejected"]);

/** Follow a run: live progress over SSE, then the authoritative result from GET /v1/runs/{id}. */
export async function followRun(runId: string, onStep: (label: string) => void, signal: AbortSignal): Promise<Run> {
  await Promise.race([
    streamRunEvents(runId, api.authHeader(), (e) => STEP_LABEL[e.event] && onStep(STEP_LABEL[e.event]), signal),
    new Promise((r) => setTimeout(r, 60_000)),
  ]);
  for (let i = 0; i < 120 && !signal.aborted; i++) {
    const run = await api.run(runId);
    if (TERMINAL.has(run.status)) return run;
    await new Promise((r) => setTimeout(r, 500));
  }
  throw new Error("timed out waiting for the answer");
}
