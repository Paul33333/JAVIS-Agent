/**
 * Live events — the backend tells us *what changed* (GET /events, see
 * user_events.py) and the app re-reads it, instead of polling on a timer.
 *
 * Events are invalidations, never data: `conversations`, `run`, `inbox`,
 * `projects` (+ ids), and `hello` / `resync`, which mean "re-read everything"
 * (sent on every (re)connect and when the server dropped a backlog).
 *
 * One connection per browser, not per tab. Browsers allow only 6 HTTP/1.1
 * connections per origin (dev, plain-HTTP deployments) across ALL tabs, and a
 * run stream already holds one — a long-lived stream per tab would starve the
 * app's own requests after a few tabs. The tabs elect a leader with the Web
 * Locks API (the lock is released when its tab closes or crashes, and the
 * next waiting tab takes over); the leader holds the stream and relays every
 * event, plus a heartbeat, over a BroadcastChannel. A follower that hears
 * nothing for STALE_MS (a frozen or wedged leader) reports `live: false`, and
 * the callers' fallback polling takes over until it hears from one again.
 */
import { create } from 'zustand';
import { apiHeaders, useChatStore } from './chatStore';

export type LiveEvent =
  | { type: 'hello' | 'resync' }
  | { type: 'conversations' | 'projects'; ids?: string[] }
  | { type: 'run'; conversation_id: string; active: boolean }
  | { type: 'inbox' }
  /** Javis notices (dra-notify) changed: a new one, or some were read; or
      (`tasks`) a dra-task started, ended or was seen. */
  | { type: 'javis'; notification_id?: number; tasks?: boolean; watches?: boolean; followups?: boolean }
  | { type: 'memories' }
  | { type: 'skills' }
  | { type: 'mcp' }
  /** A turn's workspace snapshot (taken after its answer) finished or failed. */
  | { type: 'workspace'; conversation_id: string };

/** The server sends `: keepalive` every 15 s; three missed means it is dead
    (same rule as the run stream's watchdog in chatStore.readSSE). */
const IDLE_TIMEOUT_MS = 45_000;
/** A follower that heard neither an event nor a heartbeat for this long. */
const STALE_MS = 45_000;
const RETRY_MS = [1_000, 2_000, 5_000, 10_000, 30_000];

interface LiveState {
  /** Changes are being pushed to this tab right now. When false, callers
      fall back to polling (the pre-live behaviour). */
  live: boolean;
}

export const useLiveStore = create<LiveState>(() => ({ live: false }));

const listeners = new Set<(e: LiveEvent) => void>();

/** Subscribe to live events in this tab; returns the unsubscribe. */
export function onLiveEvent(fn: (e: LiveEvent) => void): () => void {
  listeners.add(fn);
  return () => { listeners.delete(fn); };
}

function emit(e: LiveEvent) {
  for (const fn of [...listeners]) {
    try { fn(e); } catch (err) { console.error('live event handler failed:', err); }
  }
}

function setLive(live: boolean) {
  if (useLiveStore.getState().live !== live) useLiveStore.setState({ live });
}

type Relay =
  | { kind: 'event'; event: LiveEvent }
  | { kind: 'beat'; live: boolean }
  /** A tab that just started asks the leader for its state, rather than
      waiting up to a keepalive interval to learn whether pushes work. */
  | { kind: 'ping' };

function wait(ms: number, signal: AbortSignal) {
  return new Promise<void>(resolve => {
    const t = setTimeout(resolve, ms);
    signal.addEventListener('abort', () => { clearTimeout(t); resolve(); }, { once: true });
  });
}

/** Read one /events response until it ends, fails or goes silent. */
async function pump(res: Response, onEvent: (e: LiveEvent) => void, onBeat: () => void) {
  const reader = res.body!.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  while (true) {
    let timer: ReturnType<typeof setTimeout> | undefined;
    const idle = new Promise<never>((_, reject) => {
      timer = setTimeout(() => reject(new Error('live events idle timeout')), IDLE_TIMEOUT_MS);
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
    if (chunk.done) return;
    buffer += decoder.decode(chunk.value, { stream: true });
    const lines = buffer.split('\n');
    buffer = lines.pop() || '';
    for (const line of lines) {
      if (line.startsWith(':')) { onBeat(); continue; }
      if (!line.startsWith('data: ')) continue;
      try {
        onEvent(JSON.parse(line.slice(6)) as LiveEvent);
      } catch { /* malformed — skip */ }
    }
  }
}

/** The leader's side: hold the stream, reconnecting with backoff, until
    `signal` aborts (logout / unmount) or the session is gone (401). */
async function lead(signal: AbortSignal, publish: (r: Relay) => void) {
  let attempt = 0;
  while (!signal.aborted) {
    try {
      const res = await fetch('/api/events', { headers: apiHeaders(), signal });
      if (res.status === 401) {
        useChatStore.getState().logout();
        return;
      }
      if (!res.ok || !res.body) throw new Error(`HTTP ${res.status}`);
      await pump(
        res,
        event => {
          if (event.type === 'hello') attempt = 0;
          setLive(true);
          emit(event);
          publish({ kind: 'event', event });
        },
        () => { setLive(true); publish({ kind: 'beat', live: true }); },
      );
    } catch {
      // network error / idle timeout / abort — fall through to retry
    }
    setLive(false);
    publish({ kind: 'beat', live: false });
    if (signal.aborted) return;
    await wait(RETRY_MS[Math.min(attempt++, RETRY_MS.length - 1)], signal);
  }
}

/** Start receiving live events in this tab for `userId`; returns the stop.
    Every tab calls this — only the elected one opens a connection. */
export function startLiveEvents(userId: string): () => void {
  const name = `dra-live-events:${userId}`;
  const abort = new AbortController();
  const channel = typeof BroadcastChannel !== 'undefined' ? new BroadcastChannel(name) : null;
  let leader = false;
  let lastHeard = 0;
  const publish = (r: Relay) => { try { channel?.postMessage(r); } catch { /* closed */ } };

  if (channel) {
    channel.onmessage = (m: MessageEvent<Relay>) => {
      if (!m.data) return;
      if (m.data.kind === 'ping') {
        if (leader) publish({ kind: 'beat', live: useLiveStore.getState().live });
        return;
      }
      if (leader) return;
      lastHeard = Date.now();
      if (m.data.kind === 'event') {
        setLive(true);
        emit(m.data.event);
      } else {
        setLive(m.data.live);
      }
    };
  }
  const stale = setInterval(() => {
    if (!leader && Date.now() - lastHeard > STALE_MS) setLive(false);
  }, 5_000);

  const run = async () => {
    leader = true;
    try {
      await lead(abort.signal, publish);
    } finally {
      leader = false;
    }
  };

  if (channel && typeof navigator !== 'undefined' && navigator.locks) {
    publish({ kind: 'ping' });
    navigator.locks.request(name, { signal: abort.signal }, run)
      .catch(() => { /* aborted while waiting for the lock */ });
  } else {
    // No way to coordinate with other tabs: each holds its own stream.
    run();
  }

  return () => {
    abort.abort();
    clearInterval(stale);
    channel?.close();
    setLive(false);
  };
}
