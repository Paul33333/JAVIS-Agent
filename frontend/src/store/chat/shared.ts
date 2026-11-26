/**
 * Helpers shared by the chat store's slices: ids, auth headers, the
 * turn-family reset, and a handle on the assembled store for the few
 * module-level helpers that run outside a slice (bindStore is called once,
 * right after the store is created).
 */
import type { ContextUsage } from '../../utils/contextUsage';
import type { StoreApi } from 'zustand';
import type { ChatState } from './types';
import type { BgAgentView } from '../../types';
import type { ModelRetryView, RoundCheckpoint } from './messagesSlice';
import type { PendingSteer } from './steerSlice';

let api: StoreApi<ChatState> | null = null;

export function bindStore(store: StoreApi<ChatState>) {
  api = store;
}

/** The assembled chat store (see bindStore). */
export function chatStoreApi(): StoreApi<ChatState> {
  return api!;
}

export function generateId(): string {
  return Date.now().toString(36) + Math.random().toString(36).slice(2, 8);
}

export function getToken(): string | null {
  try { return localStorage.getItem('dra-token'); } catch { return null; }
}

/**
 * The signed-in user's JWT and nothing else. A key built into the bundle is
 * public: anyone who loads the login page has it (tests/test_api_key_access.py).
 */
export function apiHeaders(): Record<string, string> {
  const headers: Record<string, string> = {};
  const token = getToken();
  if (token) {
    headers['Authorization'] = `Bearer ${token}`;
  }
  return headers;
}

/**
 * Handles an expired/invalid session. Clearing the token re-renders
 * ProtectedRoute, which redirects to /login — without this a 401 left the
 * app alive but permanently empty (blank sidebar, blank chat, no message).
 */
export function handleAuthFailure(res: Response): boolean {
  if (res.status !== 401) return false;
  chatStoreApi().getState().logout();
  return true;
}

export const sleep = (ms: number) => new Promise(r => setTimeout(r, ms));

/** Everything tied to the live turn's UI. Reset together: the desktop
    sandbox dies with its turn, so a stale URL is a dead credential, a stale
    takeover flag would park tool rows forever, and a stale human request
    could never be answered (its run is over). */
export const TURN_CLEARED = {
  desktopStreamUrl: null,
  desktopOpen: false,
  desktopControlUrl: null,
  takeoverActive: false,
  takeoverError: null,
  humanRequest: null,
  humanRequestError: null,
  // Background sub-agents die with their turn; a mid-run message still
  // pending at the end is handed back to the composer FIRST
  // (restoreUnappliedSteers) by whoever ends the turn.
  bgAgents: {} as Record<string, BgAgentView>,
  pendingSteers: [] as PendingSteer[],
  contextUsage: null as ContextUsage | null,
  roundCheckpoint: null as RoundCheckpoint | null,
  modelRetry: null as ModelRetryView | null,
  workspaceWait: false,
} as const;

/** Leaving a conversation whose desktop WE control: hand the mouse back.
    The run keeps going server-side, and nobody would be left to release it
    — the agent would sit parked until the server's auto-release. */
export function releaseTakeoverOnLeave(convId: string | null, controlUrl: string | null) {
  if (!convId || !controlUrl) return;
  fetch(`/api/conversations/${convId}/desktop/release`, {
    method: 'POST', headers: apiHeaders(), keepalive: true,
  }).catch(() => { /* best-effort — the server auto-releases anyway */ });
}
