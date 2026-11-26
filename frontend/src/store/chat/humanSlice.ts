/** Desktop takeover and the agent's questions to the user (dra-ask / desktop hand-off). */
import type { StateCreator } from 'zustand';
import type { ChatState } from './types';
import type { HumanRequest } from '../../types';
import { apiHeaders, handleAuthFailure, releaseTakeoverOnLeave } from './shared';

export interface HumanSlice {
  /** Full-control noVNC URL while the human has taken over the desktop
      (POST …/desktop/takeover). Same live-credential rules as the view-only
      URL: owner-only response, never persisted, dropped with the stream. */
  desktopControlUrl: string | null;
  /** A takeover request is in flight (the server waits for the agent's
      current action to finish before handing over the mouse). */
  takeoverBusy: boolean;
  /** Server-side truth (desktop_takeover SSE): a human holds the desktop's
      mouse. Can be true without desktopControlUrl — taken over from another
      tab, or before a refresh — and flips false when the server auto-releases
      a forgotten takeover. Drives the parked state of desktop tool rows. */
  takeoverActive: boolean;
  /** Last takeover failure, shown in the desktop panel (e.g. 409 while the
      agent's action is still running). */
  takeoverError: string | null;
  /** The agent is waiting for the user — a desktop hand-off or a `dra-ask`
      question. Its tool call is parked until the user answers / skips or the
      timeout fires. Drives the card above the composer, the desktop panel's
      guidance card, the waiting-on-you tool row and the tab title. */
  humanRequest: HumanRequest | null;
  /** A failed answer POST, shown in the card (the card is NOT cleared: the
      agent is still parked until its timeout). */
  humanRequestError: string | null;
  requestTakeover: () => Promise<void>;
  answerHumanRequest: (outcome: 'answered' | 'skipped', answer?: string) => Promise<boolean>;
  releaseTakeover: () => Promise<void>;
}

export const createHumanSlice: StateCreator<ChatState, [], [], HumanSlice> = (set, get) => ({
  desktopControlUrl: null,
  takeoverBusy: false,
  takeoverActive: false,
  takeoverError: null,
  humanRequest: null,
  humanRequestError: null,

  requestTakeover: async () => {
    const { currentConversationId, desktopStreamUrl, takeoverBusy, desktopControlUrl } = get();
    if (!currentConversationId || !desktopStreamUrl || takeoverBusy || desktopControlUrl) return;
    set({ takeoverBusy: true, takeoverError: null });
    try {
      const res = await fetch(
        `/api/conversations/${currentConversationId}/desktop/takeover`,
        { method: 'POST', headers: apiHeaders() },
      );
      if (handleAuthFailure(res)) return;
      if (!res.ok) {
        let detail = `HTTP ${res.status}`;
        try { detail = (await res.json()).detail || detail; } catch { /* not JSON */ }
        set({ takeoverError: detail });
        return;
      }
      const data = await res.json();
      // Switched away while the request waited for the agent's action?
      // Then the mouse is ours with nobody watching — hand it straight back.
      if (get().currentConversationId !== currentConversationId) {
        releaseTakeoverOnLeave(currentConversationId, data.url || null);
        return;
      }
      // The control URL carries the stream password — same live-credential
      // rules as the view-only one: this transient state is its only home.
      set({ desktopControlUrl: data.url || null, takeoverActive: !!data.url });
    } catch (err) {
      console.error('Desktop takeover failed:', err);
      set({ takeoverError: '接管请求失败，请重试' });
    } finally {
      set({ takeoverBusy: false });
    }
  },

  answerHumanRequest: async (outcome, answer = '') => {
    const { currentConversationId, humanRequest } = get();
    if (!currentConversationId || !humanRequest) return false;
    const requestId = humanRequest.requestId;
    const convId = currentConversationId;
    try {
      const res = await fetch(
        `/api/conversations/${convId}/human/${encodeURIComponent(requestId)}`,
        {
          method: 'POST',
          headers: { ...apiHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify({ outcome, answer }),
        },
      );
      if (handleAuthFailure(res)) return false;
      // A failed POST must NOT clear the card: the server keeps the agent
      // parked until its timeout, and a card dropped here could never be
      // answered.
      if (!res.ok) {
        if (get().humanRequest?.requestId === requestId) {
          set({ humanRequestError: '提交失败，请重试' });
        }
        return false;
      }
      let ok = true;
      try {
        ok = (await res.json()).ok !== false;
      } catch { /* non-JSON body — treat as accepted */ }
      // A stale/timed-out request (ok:false) is no longer pending either.
      // Clear only if this is still the CURRENT request and conversation:
      // a delayed response for request A must not hide a newer request B.
      const now = get();
      if (now.humanRequest?.requestId !== requestId
          || now.currentConversationId !== convId) {
        return ok;
      }
      const wasDesktop = now.humanRequest?.kind === 'desktop';
      set({
        humanRequest: null,
        humanRequestError: null,
        ...(wasDesktop ? { desktopControlUrl: null, takeoverActive: false } : {}),
      });
      return ok;
    } catch {
      if (get().humanRequest?.requestId === requestId) {
        set({ humanRequestError: '提交失败，请重试' });
      }
      return false;
    }
  },

  releaseTakeover: async () => {
    const { currentConversationId, takeoverActive } = get();
    if (!currentConversationId || !takeoverActive) return;
    try {
      await fetch(
        `/api/conversations/${currentConversationId}/desktop/release`,
        { method: 'POST', headers: apiHeaders() },
      );
    } catch { /* best-effort — the server auto-releases / cleanup releases */ }
    set({ desktopControlUrl: null, takeoverActive: false });
  },
});
