/**
 * Scheduled tasks (定时任务) — list/detail cache, editor state and the
 * notification inbox. Kept out of chatStore on purpose: the two only meet at
 * conversation ids (a run's result is an ordinary conversation, opened via
 * /chat/:id like any other).
 */
import { create } from 'zustand';
import { apiHeaders, useChatStore } from './chatStore';
import type { ScheduleSpec, ScheduledTask, TaskDraft, TaskLimits, TaskRun } from '../types';

export class TaskApiError extends Error {
  status: number;
  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

/** fetch + auth headers + the backend's `detail` as the error message.
    A 401 logs out (same as chatStore) — ProtectedRoute then redirects. */
export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  const res = await fetch(`/api${path}`, {
    ...init,
    headers: {
      ...(init.body ? { 'Content-Type': 'application/json' } : {}),
      ...apiHeaders(),
      ...(init.headers || {}),
    },
  });
  if (res.status === 401) {
    useChatStore.getState().logout();
    throw new TaskApiError('登录已过期，请重新登录', 401);
  }
  if (!res.ok) {
    let detail = `请求失败（HTTP ${res.status}）`;
    try {
      const body = await res.json();
      if (typeof body?.detail === 'string') detail = body.detail;
    } catch { /* non-JSON error body */ }
    throw new TaskApiError(detail, res.status);
  }
  return res.json() as Promise<T>;
}

export interface TaskDetail {
  task: ScheduledTask;
  runs: TaskRun[];
  upcoming: string[];
}

export interface Inbox {
  unread: TaskRun[];
  unread_count: number;
  running: TaskRun[];
}

/** Which task the editor modal is showing — `task` set = editing it. */
export interface EditorState {
  draft: TaskDraft;
  task?: ScheduledTask;
}

interface TaskState {
  tasks: ScheduledTask[];
  tasksLoaded: boolean;
  tasksError: string | null;
  schedulerEnabled: boolean;
  limits: TaskLimits | null;
  defaultTimezone: string | null;
  details: Record<string, TaskDetail>;
  inbox: Inbox;
  editor: EditorState | null;

  fetchTasks: () => Promise<void>;
  fetchTask: (id: string) => Promise<TaskDetail>;
  createTask: (draft: TaskDraft) => Promise<ScheduledTask>;
  updateTask: (id: string, patch: Partial<TaskDraft>) => Promise<ScheduledTask>;
  deleteTask: (id: string) => Promise<void>;
  runTask: (id: string) => Promise<{ run_id: number; conversation_id: string }>;
  previewSchedule: (schedule: ScheduleSpec, timezone: string) => Promise<string[]>;
  fetchInbox: () => Promise<Inbox | null>;
  markRead: (sel: { run_ids?: number[]; conversation_id?: string; task_id?: string; all?: boolean }) => Promise<void>;
  openEditor: (state: EditorState) => void;
  closeEditor: () => void;
}

function upsert(tasks: ScheduledTask[], task: ScheduledTask): ScheduledTask[] {
  const i = tasks.findIndex(t => t.id === task.id);
  if (i < 0) return [task, ...tasks];
  const next = tasks.slice();
  next[i] = task;
  return next;
}

export const useTaskStore = create<TaskState>((set, get) => ({
  tasks: [],
  tasksLoaded: false,
  tasksError: null,
  schedulerEnabled: true,
  limits: null,
  defaultTimezone: null,
  details: {},
  inbox: { unread: [], unread_count: 0, running: [] },
  editor: null,

  fetchTasks: async () => {
    try {
      const data = await api<{
        tasks: ScheduledTask[]; scheduler_enabled: boolean; limits: TaskLimits; default_timezone: string;
      }>('/scheduled-tasks');
      set({
        tasks: data.tasks || [], tasksLoaded: true, tasksError: null,
        schedulerEnabled: data.scheduler_enabled !== false,
        limits: data.limits || null, defaultTimezone: data.default_timezone || null,
      });
    } catch (err) {
      set({ tasksLoaded: true, tasksError: err instanceof Error ? err.message : '加载失败' });
    }
  },

  fetchTask: async (id) => {
    const detail = await api<TaskDetail>(`/scheduled-tasks/${id}`);
    set(state => ({
      details: { ...state.details, [id]: detail },
      tasks: upsert(state.tasks, detail.task),
    }));
    return detail;
  },

  createTask: async (draft) => {
    const { task } = await api<{ task: ScheduledTask }>('/scheduled-tasks', {
      method: 'POST', body: JSON.stringify(draft),
    });
    set(state => ({ tasks: upsert(state.tasks, task) }));
    return task;
  },

  updateTask: async (id, patch) => {
    const { task } = await api<{ task: ScheduledTask }>(`/scheduled-tasks/${id}`, {
      method: 'PATCH', body: JSON.stringify(patch),
    });
    set(state => ({
      tasks: upsert(state.tasks, task),
      details: state.details[id] ? { ...state.details, [id]: { ...state.details[id], task } } : state.details,
    }));
    return task;
  },

  deleteTask: async (id) => {
    await api(`/scheduled-tasks/${id}`, { method: 'DELETE' });
    set(state => {
      const details = { ...state.details };
      delete details[id];
      return { tasks: state.tasks.filter(t => t.id !== id), details };
    });
  },

  runTask: async (id) => {
    const res = await api<{ run_id: number; conversation_id: string }>(
      `/scheduled-tasks/${id}/run`, { method: 'POST' });
    // The run shows up as a running conversation in the sidebar.
    useChatStore.getState().fetchConversations();
    get().fetchInbox();
    return res;
  },

  previewSchedule: async (schedule, timezone) => {
    const data = await api<{ next_runs: string[] }>('/scheduled-tasks/preview', {
      method: 'POST', body: JSON.stringify({ schedule, timezone, count: 3 }),
    });
    return data.next_runs || [];
  },

  fetchInbox: async () => {
    try {
      const inbox = await api<Inbox>('/scheduled-tasks/inbox');
      set({ inbox });
      return inbox;
    } catch {
      return null;
    }
  },

  markRead: async (sel) => {
    // Optimistic: the badge must clear the moment the user looks.
    set(state => {
      const keep = (r: TaskRun) => !(
        sel.all
        || (sel.run_ids && sel.run_ids.includes(r.id))
        || (sel.conversation_id && r.conversation_id === sel.conversation_id)
        || (sel.task_id && r.task_id === sel.task_id)
      );
      const unread = state.inbox.unread.filter(keep);
      const removed = state.inbox.unread.length - unread.length;
      return {
        inbox: {
          ...state.inbox, unread,
          unread_count: sel.all ? 0 : Math.max(0, state.inbox.unread_count - removed),
        },
      };
    });
    try {
      await api('/scheduled-tasks/inbox/read', { method: 'POST', body: JSON.stringify(sel) });
    } catch { /* next inbox poll restores the truth */ }
  },

  openEditor: (editor) => set({ editor }),
  closeEditor: () => set({ editor: null }),
}));
