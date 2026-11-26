/** Mid-run steering (messages to the RUNNING agent) and the turn's background sub-agents. */
import type { ContextUsage } from '../../utils/contextUsage';
import type { StateCreator } from 'zustand';
import type { ChatState } from './types';
import type { BgAgentView } from '../../types';
import { apiHeaders, handleAuthFailure } from './shared';

export interface PendingSteer {
  id: string;
  text: string;
}

export interface SteerSlice {
  /** Sent mid-run, not yet in the agent's context (the server applies them
      at the agent's next step and confirms with a `user_steer` event). */
  pendingSteers: PendingSteer[];
  /** This turn's background sub-agents by name (from `bg_agent` events). */
  bgAgents: Record<string, BgAgentView>;
  /** How full the main agent's context is (from `context_usage` events). */
  contextUsage: ContextUsage | null;
  /** Send `text` to the running turn. False when there is no run to take it
      (it just ended, or never started) — the caller keeps the text. */
  sendSteer: (text: string) => Promise<boolean>;
  /** The turn is over with messages still pending: they never reached the
      agent, so put them back into the composer instead of losing them. */
  restoreUnappliedSteers: (texts?: string[]) => void;
}

export const createSteerSlice: StateCreator<ChatState, [], [], SteerSlice> = (set, get) => ({
  pendingSteers: [],
  bgAgents: {},
  contextUsage: null,

  sendSteer: async (text: string) => {
    const convId = get().currentConversationId;
    const body = text.trim();
    if (!convId || !body || !get().isStreaming) return false;
    try {
      const res = await fetch(`/api/conversations/${convId}/steer`, {
        method: 'POST',
        headers: { ...apiHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify({ text: body }),
      });
      if (handleAuthFailure(res) || !res.ok) return false;
      const data = await res.json();
      if (!data.ok || !data.id) return false;
      if (get().currentConversationId !== convId) return true;
      // The confirming event may have raced ahead of this response.
      const applied = get().messages.some(m => m.segments.some(
        s => s.type === 'steer' && s.steerId === data.id));
      if (!applied) set(state => ({ pendingSteers: [...state.pendingSteers, { id: data.id, text: body }] }));
      set(state => ({ followLatestTick: state.followLatestTick + 1 }));
      return true;
    } catch {
      return false;
    }
  },

  restoreUnappliedSteers: (texts?: string[]) => {
    const lost = texts ?? get().pendingSteers.map(p => p.text);
    set({ pendingSteers: [] });
    if (lost.length === 0) return;
    get().setComposerText([get().composerText, ...lost].filter(Boolean).join('\n\n'));
  },
});
