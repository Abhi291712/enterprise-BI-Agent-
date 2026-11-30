/**
 * Server-sent events over fetch (EventSource cannot send an Authorization header).
 * Supports Last-Event-ID so a dropped stream resumes where it stopped.
 */
export interface SseEvent {
  id?: string;
  event: string;
  data: string;
}

/** Parse complete events out of a text buffer; returns the events and the unparsed remainder. */
export function parseSse(buffer: string): { events: SseEvent[]; rest: string } {
  const events: SseEvent[] = [];
  const blocks = buffer.replace(/\r\n/g, "\n").split("\n\n");
  const rest = blocks.pop() ?? "";
  for (const block of blocks) {
    const ev: SseEvent = { event: "message", data: "" };
    const data: string[] = [];
    for (const line of block.split("\n")) {
      if (!line || line.startsWith(":")) continue;
      const i = line.indexOf(":");
      const field = i === -1 ? line : line.slice(0, i);
      const value = i === -1 ? "" : line.slice(i + 1).replace(/^ /, "");
      if (field === "event") ev.event = value;
      else if (field === "data") data.push(value);
      else if (field === "id") ev.id = value;
    }
    ev.data = data.join("\n");
    if (data.length || ev.event !== "message") events.push(ev);
  }
  return { events, rest };
}

export async function streamRunEvents(
  runId: string,
  headers: Record<string, string>,
  onEvent: (e: SseEvent) => void,
  signal: AbortSignal,
): Promise<void> {
  let lastId: string | undefined;
  for (let attempt = 0; attempt < 3 && !signal.aborted; attempt++) {
    try {
      const res = await fetch(`/v1/runs/${runId}/events`, {
        headers: { ...headers, Accept: "text/event-stream", ...(lastId ? { "Last-Event-ID": lastId } : {}) },
        signal,
      });
      if (!res.ok || !res.body) return;
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buf = "";
      for (;;) {
        const { value, done } = await reader.read();
        if (done) return;
        buf += decoder.decode(value, { stream: true });
        const { events, rest } = parseSse(buf);
        buf = rest;
        for (const e of events) {
          if (e.id) lastId = e.id;
          onEvent(e);
        }
      }
    } catch {
      if (signal.aborted) return;
      await new Promise((r) => setTimeout(r, 500 * (attempt + 1)));
    }
  }
}
