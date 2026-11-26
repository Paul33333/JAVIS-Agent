/**
 * Memory (记忆) — the user's side of long-term memory: the two switches,
 * the files of each scope, their history, and the transcript's 撤销.
 *
 * Scopes are keyed '' (the user's own memory) or a project id. Every write
 * re-reads the scope it touched; a `memories` live event re-reads every scope
 * that has been loaded (another tab, or the agent writing mid-turn).
 */
import { create } from 'zustand';
import { api } from './taskStore';
import type { MemoryWrite } from '../types';

export interface MemorySettings {
  enabled: boolean;
  auto_write: boolean;
}

export interface MemoryFile {
  id: string;
  scope: 'user' | 'project';
  project_id: string | null;
  name: string;
  content: string;
  size: number;
  description: string;
  core: boolean;
  path: string;
  created_at: string;
  updated_at: string;
}

export interface MemoryRevision {
  id: number;
  file_id: string;
  content: string;
  size: number;
  actor: 'agent' | 'scheduled' | 'user';
  actor_ref: string | null;
  task_name: string | null;
  conversation_id: string | null;
  created_at: string;
}

export interface MemoryUsage {
  files: number;
  bytes: number;
  max_files: number;
  max_bytes: number;
}

export interface MemoryScope {
  files: MemoryFile[];
  usage: MemoryUsage | null;
  coreFile: string;
  loaded: boolean;
  error: string | null;
}

export type { MemoryWrite } from '../types';

const EMPTY_SCOPE: MemoryScope = { files: [], usage: null, coreFile: '', loaded: false, error: null };

interface MemoryState {
  settings: MemorySettings | null;
  scopes: Record<string, MemoryScope>;
  /** Transcript writes already undone (keyed by revision id) — this session. */
  undone: Record<number, true>;
  fetchSettings: () => Promise<void>;
  updateSettings: (patch: Partial<MemorySettings>) => Promise<void>;
  fetchScope: (projectId?: string | null) => Promise<void>;
  refreshLoaded: () => void;
  create: (name: string, content: string, projectId?: string | null) => Promise<MemoryFile>;
  update: (file: MemoryFile, patch: { content?: string; name?: string }) => Promise<MemoryFile>;
  remove: (file: MemoryFile) => Promise<void>;
  revisions: (fileId: string) => Promise<MemoryRevision[]>;
  restore: (file: Pick<MemoryFile, 'id' | 'project_id'>, revisionId: number, before: boolean) => Promise<void>;
  undoWrite: (w: MemoryWrite) => Promise<void>;
}

export const scopeKey = (projectId?: string | null) => projectId || '';

export const useMemoryStore = create<MemoryState>((set, get) => ({
  settings: null,
  scopes: {},
  undone: {},

  fetchSettings: async () => {
    const settings = await api<MemorySettings>('/memory/settings');
    set({ settings });
  },

  updateSettings: async (patch) => {
    const prev = get().settings;
    if (prev) set({ settings: { ...prev, ...patch } });  // optimistic
    try {
      set({ settings: await api<MemorySettings>('/memory/settings', {
        method: 'PATCH', body: JSON.stringify(patch),
      }) });
    } catch (err) {
      set({ settings: prev });
      throw err;
    }
  },

  fetchScope: async (projectId) => {
    const key = scopeKey(projectId);
    try {
      const out = await api<{ files: MemoryFile[]; usage: MemoryUsage; core_file: string }>(
        projectId ? `/memories?project_id=${encodeURIComponent(projectId)}` : '/memories');
      set(s => ({ scopes: { ...s.scopes, [key]: {
        files: out.files, usage: out.usage, coreFile: out.core_file, loaded: true, error: null,
      } } }));
    } catch (err) {
      set(s => ({ scopes: { ...s.scopes, [key]: {
        ...(s.scopes[key] || EMPTY_SCOPE), loaded: true,
        error: err instanceof Error ? err.message : '加载记忆失败',
      } } }));
    }
  },

  refreshLoaded: () => {
    const { scopes, fetchScope, settings, fetchSettings } = get();
    for (const key of Object.keys(scopes)) fetchScope(key || null);
    if (settings) fetchSettings().catch(() => {});
  },

  create: async (name, content, projectId) => {
    const file = await api<MemoryFile>('/memories', {
      method: 'POST', body: JSON.stringify({ name, content, project_id: projectId || null }),
    });
    await get().fetchScope(projectId);
    return file;
  },

  update: async (file, patch) => {
    const out = await api<MemoryFile>(`/memories/${file.id}`, {
      method: 'PUT', body: JSON.stringify(patch),
    });
    await get().fetchScope(file.project_id);
    return out;
  },

  remove: async (file) => {
    await api(`/memories/${file.id}`, { method: 'DELETE' });
    await get().fetchScope(file.project_id);
  },

  revisions: async (fileId) =>
    (await api<{ revisions: MemoryRevision[] }>(`/memories/${fileId}/revisions`)).revisions,

  restore: async (file, revisionId, before) => {
    await api(`/memories/${file.id}/restore`, {
      method: 'POST', body: JSON.stringify({ revision_id: revisionId, before }),
    });
    const key = scopeKey(file.project_id);
    if (get().scopes[key]) await get().fetchScope(file.project_id);
  },

  undoWrite: async (w) => {
    await api(`/memories/${w.file_id}/restore`, {
      method: 'POST', body: JSON.stringify({ revision_id: w.revision_id, before: true }),
    });
    set(s => ({ undone: { ...s.undone, [w.revision_id]: true } }));
    get().refreshLoaded();
  },
}));

export function getScope(scopes: Record<string, MemoryScope>, projectId?: string | null): MemoryScope {
  return scopes[scopeKey(projectId)] || EMPTY_SCOPE;
}

/** Who made a revision, for the history list. */
export function revisionActor(r: MemoryRevision): string {
  if (r.actor === 'user') return '你';
  if (r.actor === 'scheduled') return r.task_name ? `定时任务 · ${r.task_name}` : '定时任务';
  return 'Agent';
}
