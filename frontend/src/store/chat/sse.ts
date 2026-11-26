/**
 * The SSE wire: reading a run's event stream, and mapping the server's clock
 * onto ours so replayed segments are dated by when they really happened.
 */
import type { SSEEvent } from '../../types';

// Server-clock mapping for segment start times. Every SSE event carries the
// server's `ts`; each subscription opens with a `: now` comment giving the
// server's current time, so clockOffset = client − server clock. While an
// event is dispatched, eventTime is when it *happened* in client time — on a
// replay after re-attach that is minutes ago, not "now", so step timers and
// durations survive a refresh instead of restarting at 0.
let clockOffset = 0;
let eventTime: number | null = null;

/** Start time for a segment created by the event being handled. */
export function evNow(): number {
  const now = Date.now() / 1000;
  return eventTime === null ? now : Math.min(eventTime, now);
}

/** Run `fn` (which handles one SSE event) with evNow() reporting that event's
    server time — on a replay after re-attach that is minutes ago, not now. */
export function atEventTime(ts: unknown, fn: () => void) {
  eventTime = typeof ts === 'number' && Number.isFinite(ts) ? ts + clockOffset : null;
  try {
    fn();
  } finally {
    eventTime = null;
  }
}

/** client − server clock, in seconds (from the last `: now` comment). */
export function serverClockOffset(): number {
  return clockOffset;
}

/**
 * Pump an SSE response into `onEvent`. `counter.n` counts every `data:` event
 * (incl. `[DONE]`) — the backend buffers exactly one `data:` line per event,
 * so the count is the replay offset for GET /runs/{id}?after=N. SSE comment
 * lines (`: keepalive`) are ignored.
 */
// The server sends `: keepalive` every 15 s while a run is idle, so this much
// silence means the connection is dead, not quiet: the backend died behind a
// proxy that keeps the client side open, a NAT dropped it, the laptop slept.
// Without a watchdog reader.read() never returns and the UI shows "processing"
// forever; with it the stream fails like any other drop and is re-attached.
const SSE_IDLE_TIMEOUT_MS = 45_000;

export async function readSSE(res: Response, counter: { n: number }, onEvent: (e: SSEEvent) => void) {
  const reader = res.body!.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  while (true) {
    let timer: ReturnType<typeof setTimeout> | undefined;
    const idle = new Promise<never>((_, reject) => {
      timer = setTimeout(() => reject(new Error('SSE idle timeout')), SSE_IDLE_TIMEOUT_MS);
    });
    let chunk: ReadableStreamReadResult<Uint8Array>;
    try {
      chunk = await Promise.race([reader.read(), idle]);
    } catch (err) {
      reader.cancel().catch(() => { /* already gone */ });
      throw err;
    } finally {
      clearTimeout(timer);
    }
    const { done, value } = chunk;
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const lines = buffer.split('\n');
    buffer = lines.pop() || '';
    for (const line of lines) {
      if (line.startsWith(': now ')) {
        const serverNow = parseFloat(line.slice(6));
        if (Number.isFinite(serverNow)) clockOffset = Date.now() / 1000 - serverNow;
        continue;
      }
      if (!line.startsWith('data: ')) continue;
      const dataStr = line.slice(6).trim();
      if (!dataStr) continue;
      counter.n++;
      if (dataStr === '[DONE]') continue;
      try {
        onEvent(JSON.parse(dataStr) as SSEEvent);
      } catch {
        // Skip malformed events
      }
    }
  }
}
