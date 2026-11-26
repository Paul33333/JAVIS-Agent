/**
 * Javis: the owner's main line and its unread notices (dra-notify).
 * `mainlineId` stays null for any account that is not the owner (the
 * endpoints answer 404), and then nothing Javis-related renders.
 */
import { create } from 'zustand';
import { useChatStore } from './chatStore';
import { api } from './taskStore';
import { enablePush, syncPush, type PushState } from '../utils/webPush';

/** A file attached to a notice (`dra-notify --file`, javis.md §P3.19): a
    task's file points at the task's own conversation — the original. */
export interface NoticeFile {
  conversation_id: string;
  path: string;
  name: string;
  task_id?: string;
}

export type NoticeFeedback = 'useful' | 'unwanted';

export interface JavisNotice {
  id: number;
  text: string;
  conversation_id: string | null;
  created_at: string;
  read_at?: string | null;
  files?: NoticeFile[];
  /** The owner's rating (javis.md §P3.24); Javis sees it next turn. */
  feedback?: NoticeFeedback | null;
  feedback_note?: string | null;
  feedback_at?: string | null;
  /** Where it came from: a typed turn, an event turn, a task waiting. */
  source?: 'typed' | 'event' | 'task' | null;
}

export interface NoticeStats { sent: number; useful: number; unwanted: number; unrated: number }

export type JavisTaskStatus = 'queued' | 'running' | 'done' | 'failed' | 'cancelled';

/** A long piece of work the main line handed to its own conversation
    (dra-task). GET /javis/tasks: live ones first, then recently ended. */
export interface JavisTask {
  id: string;
  title: string;
  status: JavisTaskStatus;
  conversation_id: string | null;
  full_access: boolean;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  /** The owner opened it after it ended (no unread dot). */
  seen: boolean;
  summary: string;
  error: string | null;
  /** Result files (outputs/…) in the task's own workspace. */
  files: string[];
  /** A running task waits for the owner (its dra-ask / ask-human prompt). */
  waiting?: string | null;
  /** A searched row (后台 page): where the words are. */
  hit?: JavisTaskHit;
}

export interface JavisTaskHit {
  where: 'file' | 'brief' | 'question' | 'answer' | 'summary' | 'error';
  text: string;
  /** file: how many more names match. */
  more?: number;
  /** The turn of the task's conversation the message is in. */
  turn?: number;
}

/** A live turn of the main line or of a task that waits on the owner right
    now: a question (dra-ask) or a desktop hand-off (ask-human). */
export interface JavisWaiting {
  conversation_id: string;
  /** null: the main line itself. */
  task_id: string | null;
  kind: 'question' | 'desktop';
  title: string;
  prompt: string;
}

/** What Javis has in hand (GET /javis/status → summary): the main line's
    status bar and the welcome hero. */
export interface JavisSummary {
  tasks_running: number;
  tasks_queued: number;
  /** Ended tasks whose result the owner has not opened. */
  tasks_unseen: number;
  /** Absent from a backend older than javis.md §P3.32. */
  waiting?: JavisWaiting[];
  watches_active: number;
  watches_paused: number;
  followups: number;
  next_followup: string | null;
}

interface JavisState {
  mainlineId: string | null;
  /** `init` has answered: until then the main line is not known. */
  checked: boolean;
  unread: JavisNotice[];
  tasks: JavisTask[];
  tasksLoaded: boolean;
  summary: JavisSummary | null;
  fetchStatus: () => Promise<void>;
  init: () => Promise<string | null>;
  fetchTasks: () => Promise<void>;
  markTasksSeen: (ids: string[]) => Promise<void>;
  fetchUnread: () => Promise<JavisNotice[] | null>;
  markRead: (ids?: number[]) => Promise<void>;
  /** Rate a notice (null clears it); returns the stored notice. */
  rateNotice: (id: number, feedback: NoticeFeedback | null, note?: string) => Promise<JavisNotice | null>;
  /** One notice by id (a click on a system notification pins it). */
  fetchNotice: (id: number) => Promise<JavisNotice | null>;
  /** This browser's Web Push state (javis.md §P3.23); null until checked. */
  push: PushState | null;
  syncPush: () => Promise<PushState>;
  enablePush: () => Promise<PushState>;
}

/** Which conversation was the main line last time, so that a reload draws the
    home page at once instead of flashing another layout while `init` asks.
    Layout only: what is shown and done follows `mainlineId`. */
const HINT_KEY = 'javis-mainline';
function remember(id: string | null): void {
  try { if (id) localStorage.setItem(HINT_KEY, id); else localStorage.removeItem(HINT_KEY); } catch { /* not remembered */ }
}
export const forgetMainline = () => remember(null);
let hint: string | null = null;
try { hint = localStorage.getItem(HINT_KEY); } catch { /* private mode */ }
/** The main line's id for layout: the real one, else last time's until `init` answers. */
export const useMainlineForLayout = () => useJavisStore(s => s.mainlineId ?? (s.checked ? null : hint));

let initInFlight: Promise<string | null> | null = null;

export const useJavisStore = create<JavisState>((set, get) => ({
  mainlineId: null,
  checked: false,
  unread: [],
  tasks: [],
  tasksLoaded: false,
  summary: null,
  push: null,
  rateNotice: async (id, feedback, note) => {
    try {
      const r = await api<{ notification: JavisNotice }>(`/javis/notifications/${id}/feedback`, {
        method: 'POST', body: JSON.stringify({ feedback, note: note ?? null }),
      });
      set({ unread: get().unread.map(n => (n.id === id ? { ...n, ...r.notification } : n)) });
      return r.notification;
    } catch {
      return null;
    }
  },
  fetchNotice: async (id) => {
    if (!get().mainlineId) return null;
    try {
      return (await api<{ notification: JavisNotice }>(`/javis/notifications/${id}`)).notification;
    } catch {
      return null;
    }
  },
  syncPush: async () => {
    const push = await syncPush();
    set({ push });
    return push;
  },
  enablePush: async () => {
    const push = await enablePush();
    set({ push });
    return push;
  },
  init: () => {
    if (get().mainlineId) return Promise.resolve(get().mainlineId);
    // One request however many callers (app shell, home route, pages) ask at
    // once on a first load (the backend serializes creation too).
    if (!initInFlight) {
      initInFlight = (async () => {
        const token = useChatStore.getState().token;
        try {
          const r = await api<{ conversation_id: string }>('/javis/mainline', { method: 'POST' });
          if (useChatStore.getState().token !== token) return null;   // signed out meanwhile
          set({ mainlineId: r.conversation_id, checked: true });
          remember(r.conversation_id);
          api<{ summary?: JavisSummary }>('/javis/status')
            .then(st => set({ summary: st.summary ?? null }))
            .catch(() => { /* the status bar fills on the next read */ });
          return r.conversation_id;
        } catch {
          set({ checked: true });
          return null;   // not the owner (or the backend is away: the hint stays)
        } finally {
          initInFlight = null;
        }
      })();
    }
    return initInFlight;
  },
  fetchUnread: async () => {
    if (!get().mainlineId) return null;
    try {
      const r = await api<{ notifications: JavisNotice[] }>('/javis/notifications?unread=true');
      set({ unread: r.notifications });
      return r.notifications;
    } catch {
      return null;
    }
  },
  fetchStatus: async () => {
    if (!get().mainlineId) return;
    try {
      const r = await api<{ summary?: JavisSummary }>('/javis/status');
      set({ summary: r.summary ?? null });
    } catch { /* keep the last summary */ }
  },
  fetchTasks: async () => {
    if (!get().mainlineId) return;
    try {
      const r = await api<{ tasks: JavisTask[] }>('/javis/tasks');
      set({ tasks: r.tasks, tasksLoaded: true });
    } catch { /* keep the last list */ }
  },
  markTasksSeen: async (ids) => {
    if (!ids.length) return;
    set({ tasks: get().tasks.map(t => (ids.includes(t.id) ? { ...t, seen: true } : t)) });
    try {
      await api('/javis/tasks/seen', { method: 'POST', body: JSON.stringify({ ids }) });
    } catch { /* the dot comes back on the next read */ }
  },
  markRead: async (ids) => {
    const before = get().unread;
    set({ unread: ids ? before.filter(n => !ids.includes(n.id)) : [] });
    try {
      await api('/javis/notifications/read', { method: 'POST', body: JSON.stringify({ ids: ids ?? null }) });
    } catch {
      set({ unread: before });
    }
  },
}));
