import { useMemo } from 'react';
import { useChatStore } from '../store/chatStore';
import { traceKey } from '../store/chat/traceSlice';
import { buildTrace, settleTrace } from '../utils/subagentTrace';

/**
 * The sub-agent trace of one tool call: the segment's stored `traceId` once
 * the turn completed, the live mapping before that. `model` is null until
 * events are here (a stored trace is fetched by whoever shows its steps).
 */
export function useToolTrace(messageId: string, toolIndex: number, segTraceId?: string) {
  const liveId = useChatStore(s => s.traceByTool[traceKey(messageId, toolIndex)]);
  const traceId = segTraceId ?? liveId;
  const trace = useChatStore(s => (traceId ? s.subagentTraces[traceId] : undefined));
  const events = trace?.events;
  // Its turn is over: nothing still "running" in it is (see settleTrace).
  const live = useChatStore(s => !!s.messages.find(m => m.id === messageId)?.isStreaming);
  const model = useMemo(() => {
    if (!events || !events.length) return null;
    const m = buildTrace(events);
    return live ? m : settleTrace(m);
  }, [events, live]);
  return { traceId, trace, model };
}
