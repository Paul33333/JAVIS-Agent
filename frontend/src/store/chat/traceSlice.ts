/**
 * Sub-agent trajectories, by trace id: live from `subagent_trace` SSE events
 * while the turn runs, fetched on demand for a finished turn (the stored
 * trace is not part of the message segments — the tool_call segment carries
 * only `traceId` + a summary).
 *
 * Deliberately NOT in TURN_CLEARED: the panel keeps showing a just-finished
 * trace without a fetch, and the live turn's segments only learn their
 * `traceId` from `complete` — until then `traceByTool` maps the row to it.
 */
import type { StateCreator } from 'zustand';
import type { ChatState } from './types';
import type { SubagentTraceEvent } from '../../types';
import { apiHeaders, handleAuthFailure } from './shared';
import { mergeTraceEvents } from '../../utils/subagentTrace';

export interface TraceState {
  id: string;
  toolIndex: number;
  events: SubagentTraceEvent[];
  /** live = fed by the stream; loaded = fetched; loading / error = fetching. */
  status: 'live' | 'loading' | 'loaded' | 'error';
  error?: string;
}

export interface TraceSlice {
  subagentTraces: Record<string, TraceState>;
  /** `${messageId}:${toolIndex}` → trace id, for rows of the live turn. */
  traceByTool: Record<string, string>;
  ingestSubagentTrace: (messageId: string | null, traceId: string, toolIndex: number,
                        events: SubagentTraceEvent[]) => void;
  /** Fetch a stored trace unless it is already here (or on its way). */
  loadSubagentTrace: (traceId: string, toolIndex: number) => Promise<void>;
}

export const traceKey = (messageId: string, toolIndex: number) => `${messageId}:${toolIndex}`;

export const createTraceSlice: StateCreator<ChatState, [], [], TraceSlice> = (set, get) => ({
  subagentTraces: {},
  traceByTool: {},

  ingestSubagentTrace: (messageId, traceId, toolIndex, events) => {
    set(state => {
      const prev = state.subagentTraces[traceId];
      const merged = mergeTraceEvents(prev?.events ?? [], events ?? []);
      const next: Partial<ChatState> = {};
      if (!prev || merged !== prev.events || prev.status !== 'live') {
        next.subagentTraces = {
          ...state.subagentTraces,
          [traceId]: { id: traceId, toolIndex, events: merged, status: 'live' },
        };
      }
      if (messageId) {
        const k = traceKey(messageId, toolIndex);
        if (state.traceByTool[k] !== traceId) {
          next.traceByTool = { ...state.traceByTool, [k]: traceId };
        }
      }
      return next;
    });
  },

  loadSubagentTrace: async (traceId, toolIndex) => {
    const have = get().subagentTraces[traceId];
    if (have && have.status !== 'error') return;
    const convId = get().currentConversationId;
    if (!convId) return;
    set(state => ({
      subagentTraces: { ...state.subagentTraces, [traceId]: { id: traceId, toolIndex, events: [], status: 'loading' } },
    }));
    try {
      const res = await fetch(`/api/conversations/${convId}/subagent-traces/${encodeURIComponent(traceId)}`,
        { headers: apiHeaders() });
      if (handleAuthFailure(res)) return;
      if (!res.ok) throw new Error(res.status === 404 ? '没有找到这次子代理的过程记录' : `HTTP ${res.status}`);
      const data = await res.json();
      const events = Array.isArray(data.events) ? data.events as SubagentTraceEvent[] : [];
      set(state => {
        const cur = state.subagentTraces[traceId];
        // the stream got there first (re-attach while loading) — keep it
        if (cur && cur.status === 'live') return {};
        return { subagentTraces: { ...state.subagentTraces, [traceId]: {
          id: traceId, toolIndex, events: mergeTraceEvents([], events), status: 'loaded' } } };
      });
    } catch (e) {
      set(state => ({ subagentTraces: { ...state.subagentTraces, [traceId]: {
        id: traceId, toolIndex, events: [], status: 'error',
        error: e instanceof Error ? e.message : String(e) } } }));
    }
  },
});
