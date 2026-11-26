/**
 * What the home page's desk shows beyond javisStore: follow-ups, watches and
 * the recent notices. Read when the desk is on screen and again on a `javis`
 * live event; the scheduled tasks are taskStore's.
 */
import { useEffect } from 'react';
import { create } from 'zustand';
import { api, useTaskStore } from './taskStore';
import { onLiveEvent } from './liveEvents';
import { useJavisStore, type JavisNotice } from './javisStore';

export interface DeskFollowup { id: string; note: string; due: string | null }
export interface DeskWatch {
  id: string; note: string; status: 'active' | 'paused' | 'done'; last_value: string | null; last_error: string | null;
}

interface DeskState {
  followups: DeskFollowup[];
  watches: DeskWatch[];
  notices: JavisNotice[];
  loaded: boolean;
  load: () => Promise<void>;
}

const NOTICES = 30;

export const useDeskStore = create<DeskState>(set => ({
  followups: [], watches: [], notices: [], loaded: false,
  load: async () => {
    const [f, w, n] = await Promise.allSettled([
      api<{ followups: DeskFollowup[] }>('/javis/followups'),
      api<{ watches: DeskWatch[] }>('/javis/watches'),
      api<{ notifications: JavisNotice[] }>(`/javis/notifications?unread=false&limit=${NOTICES}`),
    ]);
    set(s => ({
      loaded: true,
      followups: f.status === 'fulfilled' ? f.value.followups : s.followups,
      watches: w.status === 'fulfilled' ? w.value.watches : s.watches,
      notices: n.status === 'fulfilled' ? n.value.notifications : s.notices,
    }));
  },
}));

/** Keep the desk fresh while mounted. */
export function useDeskLive() {
  const mainlineId = useJavisStore(s => s.mainlineId);
  useEffect(() => {
    if (!mainlineId) return;
    const refresh = () => { useDeskStore.getState().load(); useTaskStore.getState().fetchTasks(); };
    refresh();
    return onLiveEvent(e => {
      if (e.type === 'javis' || e.type === 'inbox' || e.type === 'hello' || e.type === 'resync') refresh();
    });
  }, [mainlineId]);
}
