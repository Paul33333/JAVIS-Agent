/**
 * Projects — a group of conversations sharing instructions + reference
 * files. Which project a conversation belongs to lives on the conversation
 * (`project_id`, chatStore); this store holds the projects themselves, the
 * per-project detail (with files) and unsaved instruction drafts, kept here
 * so leaving the project page mid-edit does not throw the draft away.
 */
import { create } from 'zustand';
import { api, TaskApiError } from './taskStore';
import { apiHeaders, useChatStore } from './chatStore';
import type { Project, ProjectFile, ProjectLimits, ProjectOutput } from '../types';

interface ProjectState {
  projects: Project[];
  loaded: boolean;
  error: string | null;
  limits: ProjectLimits | null;
  details: Record<string, Project>;
  /** Unsaved instructions per project id. */
  drafts: Record<string, string>;
  /** Result files of each project's conversations (GET /projects/{id}/outputs). */
  outputs: Record<string, { items: ProjectOutput[]; truncated: boolean }>;

  fetchProjects: () => Promise<void>;
  fetchProject: (id: string) => Promise<Project>;
  createProject: (name: string, instructions?: string) => Promise<Project>;
  updateProject: (id: string, patch: { name?: string; instructions?: string }) => Promise<Project>;
  deleteProject: (id: string) => Promise<void>;
  uploadFiles: (id: string, files: File[]) => Promise<{ replaced: string[] }>;
  deleteFile: (id: string, fileId: string) => Promise<void>;
  setDraft: (id: string, text: string | null) => void;
  fetchOutputs: (id: string) => Promise<void>;
  /** 加入项目资料. A 409 (same-named file from elsewhere) is thrown with
      status 409 — retry with onConflict 'replace' or 'rename'. */
  addOutput: (id: string, output: OutputRef, onConflict?: 'ask' | 'replace' | 'rename')
    => Promise<{ file: ProjectFile; updated: boolean; replaced: boolean }>;
}

/** One result file of one conversation, as the server verifies it. */
export interface OutputRef {
  conversation_id: string;
  path: string;
  url: string;
}

/** A detail response also refreshes the list entry (counts, updated_at). */
function absorb(state: ProjectState, p: Project): Partial<ProjectState> {
  const { files: _files, ...summary } = p;
  const exists = state.projects.some(x => x.id === p.id);
  return {
    details: { ...state.details, [p.id]: p },
    projects: exists
      ? state.projects.map(x => (x.id === p.id ? { ...x, ...summary } : x))
      : [summary, ...state.projects],
  };
}

export const useProjectStore = create<ProjectState>((set, get) => ({
  projects: [],
  loaded: false,
  error: null,
  limits: null,
  details: {},
  drafts: {},
  outputs: {},

  fetchProjects: async () => {
    try {
      const out = await api<{ projects: Project[]; limits: ProjectLimits }>('/projects');
      set({ projects: out.projects, limits: out.limits, loaded: true, error: null });
    } catch (err) {
      set({ loaded: true, error: err instanceof Error ? err.message : '加载项目失败' });
    }
  },

  fetchProject: async (id) => {
    const out = await api<{ project: Project }>(`/projects/${id}`);
    set(state => absorb(state, out.project));
    return out.project;
  },

  createProject: async (name, instructions = '') => {
    const out = await api<{ project: Project }>('/projects', {
      method: 'POST',
      body: JSON.stringify({ name, instructions }),
    });
    set(state => absorb(state, out.project));
    if (!get().limits) get().fetchProjects();
    return out.project;
  },

  updateProject: async (id, patch) => {
    const out = await api<{ project: Project }>(`/projects/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(patch),
    });
    set(state => absorb(state, out.project));
    return out.project;
  },

  deleteProject: async (id) => {
    await api(`/projects/${id}`, { method: 'DELETE' });
    set(state => {
      const details = { ...state.details };
      const drafts = { ...state.drafts };
      const outputs = { ...state.outputs };
      delete details[id];
      delete drafts[id];
      delete outputs[id];
      return { projects: state.projects.filter(p => p.id !== id), details, drafts, outputs };
    });
    // Its conversations moved back to the plain list server-side.
    useChatStore.setState(state => ({
      conversations: state.conversations.map(c => (c.project_id === id ? { ...c, project_id: null } : c)),
    }));
  },

  // Multipart, so not through `api` (it would label the body as JSON).
  uploadFiles: async (id, files) => {
    const form = new FormData();
    for (const f of files) form.append('files', f, f.name);
    const res = await fetch(`/api/projects/${id}/files`, { method: 'POST', headers: apiHeaders(), body: form });
    if (res.status === 401) {
      useChatStore.getState().logout();
      throw new TaskApiError('登录已过期，请重新登录', 401);
    }
    let body: { project?: Project; replaced?: string[]; detail?: unknown } = {};
    try { body = await res.json(); } catch { /* non-JSON error body */ }
    if (!res.ok || !body.project) {
      throw new TaskApiError(typeof body.detail === 'string' ? body.detail : `上传失败（HTTP ${res.status}）`, res.status);
    }
    const project = body.project;
    set(state => absorb(state, project));
    return { replaced: body.replaced || [] };
  },

  deleteFile: async (id, fileId) => {
    const out = await api<{ project: Project }>(`/projects/${id}/files/${fileId}`, { method: 'DELETE' });
    set(state => absorb(state, out.project));
  },

  fetchOutputs: async (id) => {
    const out = await api<{ outputs: ProjectOutput[]; truncated: boolean }>(`/projects/${id}/outputs`);
    set(state => ({ outputs: { ...state.outputs, [id]: { items: out.outputs, truncated: out.truncated } } }));
  },

  addOutput: async (id, output, onConflict = 'ask') => {
    const out = await api<{ project: Project; file: ProjectFile; updated: boolean; replaced: boolean }>(
      `/projects/${id}/files/from-output`,
      { method: 'POST', body: JSON.stringify({ ...output, on_conflict: onConflict }) },
    );
    set(state => absorb(state, out.project));
    // The outputs list marks what is in the project — refresh it if shown.
    if (get().outputs[id]) get().fetchOutputs(id).catch(() => {});
    return { file: out.file, updated: out.updated, replaced: out.replaced };
  },

  setDraft: (id, text) => set(state => {
    const drafts = { ...state.drafts };
    if (text === null) delete drafts[id];
    else drafts[id] = text;
    return { drafts };
  }),
}));

export function formatBytes(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

/** Download a project file (auth-headered fetch → blob → save). */
export async function downloadProjectFile(projectId: string, fileId: string, name: string): Promise<void> {
  const res = await fetch(`/api/projects/${projectId}/files/${fileId}?download=true`, { headers: apiHeaders() });
  if (!res.ok) throw new Error(`下载失败（HTTP ${res.status}）`);
  const url = URL.createObjectURL(await res.blob());
  const a = document.createElement('a');
  a.href = url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
