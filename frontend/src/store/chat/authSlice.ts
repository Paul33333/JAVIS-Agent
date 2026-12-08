/** Login / register / session. */
import type { StateCreator } from 'zustand';
import type { ChatState } from './types';
import type { User } from '../../types';
import { clearUserDrafts, flushDrafts } from './composerDrafts';
import { getToken } from './shared';
import { dropPush } from '../../utils/webPush';

export interface AuthSlice {
  token: string | null;
  currentUser: User | null;
  authLoading: boolean;
  login: (username: string, password: string) => Promise<void>;
  register: (username: string, password: string, inviteCode?: string) => Promise<void>;
  /** A password change issues a fresh token and kills the old one. */
  setToken: (token: string) => void;
  /** `clearDrafts`: the user chose to sign out, so nothing they typed stays on
      this browser. An expired session keeps them for the next login. */
  logout: (opts?: { clearDrafts?: boolean }) => void;
  fetchMe: () => Promise<void>;
}

export const createAuthSlice: StateCreator<ChatState, [], [], AuthSlice> = (set, get) => ({
  token: getToken(),
  currentUser: null,
  authLoading: false,

  login: async (username: string, password: string) => {
    set({ authLoading: true });
    try {
      const res = await fetch('/api/auth/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ username, password }),
      });
      if (!res.ok) {
        let detail = `Login failed (HTTP ${res.status})`;
        try {
          const err = await res.json();
          if (err.detail) detail = err.detail;
        } catch { /* response was not JSON */ }
        throw new Error(detail);
      }
      const data = await res.json();
      const user: User = data.user;
      const token: string = data.token;
      try { localStorage.setItem('dra-token', token); } catch { /* ignore */ }
      set({ token, currentUser: user, authLoading: false });
    } catch (err) {
      set({ authLoading: false });
      throw err;
    }
  },

  register: async (username: string, password: string, inviteCode?: string) => {
    set({ authLoading: true });
    try {
      const res = await fetch('/api/auth/register', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ username, password, invite_code: inviteCode || null }),
      });
      if (!res.ok) {
        let detail = `Registration failed (HTTP ${res.status})`;
        try {
          const err = await res.json();
          if (err.detail) detail = err.detail;
        } catch { /* response was not JSON */ }
        throw new Error(detail);
      }
      const data = await res.json();
      const user: User = data.user;
      const token: string = data.token;
      try { localStorage.setItem('dra-token', token); } catch { /* ignore */ }
      set({ token, currentUser: user, authLoading: false });
    } catch (err) {
      set({ authLoading: false });
      throw err;
    }
  },

  setToken: (token: string) => {
    try { localStorage.setItem('dra-token', token); } catch { /* ignore */ }
    set({ token });
  },

  logout: (opts) => {
    // This browser stops getting the account's Javis notices (javis.md
    // §P3.23); the token goes with it, read before it is removed.
    void dropPush(get().token);
    try { localStorage.removeItem('dra-token'); } catch { /* ignore */ }
    flushDrafts();
    const userId = get().currentUser?.id;
    if (opts?.clearDrafts && userId) clearUserDrafts(userId);
    set({
      token: null,
      currentUser: null,
      conversations: [],
      currentConversationId: null,
      messages: [],
      olderTurns: [],
      files: {},
      uploadedFileNames: [],
      draftProjectId: null,
      composerDraft: null,
      composerEdit: null,
      composerText: '',
      pendingFiles: [],
      pendingSkills: [],
      stashedFiles: {},
    });
  },

  fetchMe: async () => {
    const token = get().token;
    if (!token) return;
    set({ authLoading: true });
    try {
      const res = await fetch('/api/auth/me', {
        headers: { Authorization: `Bearer ${token}` },
      });
      if (res.ok) {
        const data = await res.json();
        set({ currentUser: data.user, authLoading: false });
      } else {
        // Token expired or invalid — clear it
        try { localStorage.removeItem('dra-token'); } catch { /* ignore */ }
        set({ token: null, currentUser: null, authLoading: false });
      }
    } catch {
      set({ authLoading: false });
    }
  },
});
