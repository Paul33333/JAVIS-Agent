/**
 * Skills (技能) — the built-in skills (switch on/off) and the user's own
 * (create / import a zip / edit SKILL.md / add or remove files / delete).
 *
 * Phase 2: an own skill may be bound to one project (`project_id`), every
 * save is a version (history + 恢复到此版本), and a skill draft the agent
 * wrote into a conversation's `outputs/skills/<dir>/` is saved from here
 * (保存为技能) after the user has looked at it.
 *
 * A skill is addressed by its `ref`: the DB id for an own skill,
 * `builtin/<name>` for a built-in one — the API paths are `/skills/<ref>…`.
 * A `skills` live event re-reads the list when it has been loaded (another
 * tab, or a different device).
 */
import { create } from 'zustand';
import { api, TaskApiError } from './taskStore';
import { apiHeaders, useChatStore } from './chatStore';

export interface Skill {
  id: string;
  ref: string;
  name: string;
  description: string;
  source: 'builtin' | 'user';
  /** builtin | created | imported | drafted */
  origin: string;
  /** Own skills: the project it applies in (null: every conversation). */
  project_id: string | null;
  /** Where an imported skill came from (link import / another user's share). */
  source_info?: SkillSource | null;
  enabled: boolean;
  /** Built-in only: an own skill of the same name takes its place. */
  shadowed?: boolean;
  size: number;
  file_count: number;
  version: number | null;
  created_at: string | null;
  updated_at: string | null;
  path: string;
}

export interface SkillFileInfo {
  path: string;
  size: number;
  executable: boolean;
}

export interface SkillDetail extends Skill {
  files: SkillFileInfo[];
  skill_md: string;
  risks: SkillRisk[];
  secrets_declared: SecretSpec[];
}

export interface SkillSource {
  type: 'url' | 'share';
  url?: string;
  owner?: string;
  own?: boolean;
}

export interface SkillRisk {
  level: 'high' | 'medium' | 'low';
  path: string;
  message: string;
}

export interface SecretSpec {
  name: string;
  host: string;
  header: string;
  format: string;
  description?: string;
}

export interface SecretState extends SecretSpec {
  updated_at: string;
  /** False when the server's key changed since it was stored — set it again. */
  readable: boolean;
}

/** A link / share import waiting for the user's review (the bytes shown are the bytes saved). */
export interface ImportPreview {
  token: string;
  name: string;
  description: string;
  skill_md: string;
  files: SkillFileInfo[];
  risks: SkillRisk[];
  secrets_declared: SecretSpec[];
  existing: Skill | null;
  source: SkillSource;
  /** Same name as a built-in — the import will take its place. */
  builtin: boolean;
}

export interface SkillUsage {
  picked: number;
  read: number;
  run: number;
  turns: number;
  ok: number;
  failed: number;
  last_used: string | null;
  recent: { conversation_id: string; at: string; ok: number | null }[];
}

export interface SkillFile extends SkillFileInfo {
  text: boolean;
  content: string | null;
}

export interface SkillVersion {
  id: number;
  version: number;
  name: string;
  description: string;
  source: string;
  size: number;
  file_count: number;
  created_at: string;
  current: boolean;
}

export interface SkillDraft {
  dir: string;
  path: string;
  name: string | null;
  description: string | null;
  skill_md: string;
  error: string | null;
  /** An own skill of the same name — saving makes the draft its new version. */
  existing: Skill | null;
  files: { path: string; size: number | null }[];
}

export interface SkillLimits {
  versions_keep: number;
  max_files: number;
  max_bytes: number;
  upload_max_bytes: number;
  invoke_max: number;
}

export interface SkillUsage {
  skills: number;
  bytes: number;
  max_skills: number;
  max_bytes: number;
}

interface SkillsList {
  enabled: boolean;
  builtin: Skill[];
  mine: Skill[];
  usage: SkillUsage;
  limits: SkillLimits;
}

interface SkillState {
  builtin: Skill[];
  mine: Skill[];
  usage: SkillUsage | null;
  limits: SkillLimits | null;
  /** False when the server's kill switch (DRA_SKILLS=0) is on. */
  serverEnabled: boolean;
  /** Usage over the last `usageDays` days, by skill name. */
  usage30: Record<string, SkillUsage>;
  usageDays: number;
  fetchUsage: () => Promise<void>;
  previewUrl: (url: string) => Promise<ImportPreview>;
  previewShared: (shareToken: string) => Promise<ImportPreview>;
  /** Throws TaskApiError 409 when an own skill has that name and !replace. */
  confirmImport: (token: string, replace: boolean, projectId: string | null) => Promise<Skill>;
  shareLink: (skill: Skill) => Promise<string | null>;
  createShare: (skill: Skill) => Promise<string>;
  revokeShare: (skill: Skill) => Promise<void>;
  secrets: (skill: Skill) => Promise<{ declared: SecretSpec[]; configured: SecretState[] }>;
  putSecret: (skill: Skill, name: string, spec: { host: string; header?: string; format?: string; value: string }) => Promise<SecretState[]>;
  deleteSecret: (skill: Skill, name: string) => Promise<SecretState[]>;
  loaded: boolean;
  error: string | null;
  fetch: () => Promise<void>;
  refreshIfLoaded: () => void;
  detail: (ref: string) => Promise<SkillDetail>;
  file: (ref: string, path: string) => Promise<SkillFile>;
  setEnabled: (skill: Skill, enabled: boolean) => Promise<void>;
  create: (name: string, description: string, instructions: string, projectId?: string | null) => Promise<Skill>;
  /** Throws TaskApiError 409 when an own skill has that name and !replace. */
  importArchive: (file: File, replace?: boolean, projectId?: string | null) => Promise<Skill>;
  setProject: (skill: Skill, projectId: string | null) => Promise<Skill>;
  versions: (skill: Skill) => Promise<SkillVersion[]>;
  restoreVersion: (skill: Skill, versionId: number) => Promise<Skill>;
  drafts: (conversationId: string) => Promise<SkillDraft[]>;
  /** Throws TaskApiError 409 when an own skill has that name and !replace. */
  saveDraft: (conversationId: string, dir: string, replace: boolean, projectId: string | null) => Promise<Skill>;
  updateSkillMd: (skill: Skill, text: string) => Promise<Skill>;
  addFiles: (skill: Skill, files: File[], dir: string) => Promise<SkillDetail>;
  deleteFile: (skill: Skill, path: string) => Promise<SkillDetail>;
  remove: (skill: Skill) => Promise<void>;
}

/** Multipart POST — not through `api`, which would label the body as JSON. */
async function upload<T>(path: string, form: FormData): Promise<T> {
  const res = await fetch(`/api${path}`, { method: 'POST', headers: apiHeaders(), body: form });
  if (res.status === 401) {
    useChatStore.getState().logout();
    throw new TaskApiError('登录已过期，请重新登录', 401);
  }
  let body: unknown = null;
  try { body = await res.json(); } catch { /* non-JSON error body */ }
  if (!res.ok) {
    const detail = (body as { detail?: unknown } | null)?.detail;
    throw new TaskApiError(typeof detail === 'string' ? detail : `上传失败（HTTP ${res.status}）`, res.status);
  }
  return body as T;
}

export const useSkillStore = create<SkillState>((set, get) => ({
  builtin: [],
  mine: [],
  usage: null,
  limits: null,
  serverEnabled: true,
  loaded: false,
  error: null,
  usage30: {},
  usageDays: 30,

  fetchUsage: async () => {
    try {
      const out = await api<{ days: number; skills: Record<string, SkillUsage> }>('/skills/usage');
      set({ usage30: out.skills, usageDays: out.days });
    } catch { /* numbers are optional */ }
  },

  previewUrl: (url) => api<ImportPreview>('/skills/import-url/preview', {
    method: 'POST', body: JSON.stringify({ url }),
  }),

  previewShared: (shareToken) => api<ImportPreview>(`/skills/shared/${encodeURIComponent(shareToken)}/preview`, {
    method: 'POST',
  }),

  confirmImport: async (token, replace, projectId) => {
    const out = await api<Skill>(`/skills/imports/${encodeURIComponent(token)}/confirm`, {
      method: 'POST', body: JSON.stringify({ replace, project_id: projectId }),
    });
    await get().fetch();
    return out;
  },

  shareLink: async (skill) => (await api<{ token: string | null }>(`/skills/${skill.ref}/share`)).token,

  createShare: async (skill) =>
    (await api<{ token: string }>(`/skills/${skill.ref}/share`, { method: 'POST' })).token,

  revokeShare: async (skill) => { await api(`/skills/${skill.ref}/share`, { method: 'DELETE' }); },

  secrets: (skill) => api<{ declared: SecretSpec[]; configured: SecretState[] }>(`/skills/${skill.ref}/secrets`),

  putSecret: async (skill, name, spec) =>
    (await api<{ configured: SecretState[] }>(`/skills/${skill.ref}/secrets/${encodeURIComponent(name)}`, {
      method: 'PUT', body: JSON.stringify(spec),
    })).configured,

  deleteSecret: async (skill, name) =>
    (await api<{ configured: SecretState[] }>(`/skills/${skill.ref}/secrets/${encodeURIComponent(name)}`, {
      method: 'DELETE',
    })).configured,

  fetch: async () => {
    try {
      const out = await api<SkillsList>('/skills');
      set({ builtin: out.builtin, mine: out.mine, usage: out.usage, limits: out.limits,
            serverEnabled: out.enabled, loaded: true, error: null });
    } catch (err) {
      set({ loaded: true, error: err instanceof Error ? err.message : '加载技能失败' });
    }
  },

  refreshIfLoaded: () => {
    if (get().loaded) get().fetch();
  },

  detail: (ref) => api<SkillDetail>(`/skills/${ref}`),

  file: (ref, path) => api<SkillFile>(`/skills/${ref}/file?path=${encodeURIComponent(path)}`),

  setEnabled: async (skill, enabled) => {
    const patch = (list: Skill[]) => list.map(s => (s.id === skill.id ? { ...s, enabled } : s));
    set(s => ({ builtin: patch(s.builtin), mine: patch(s.mine) }));  // optimistic
    try {
      if (skill.source === 'builtin') {
        await api(`/skills/${skill.ref}`, { method: 'PATCH', body: JSON.stringify({ enabled }) });
      } else {
        await api(`/skills/${skill.ref}`, { method: 'PUT', body: JSON.stringify({ enabled }) });
      }
    } catch (err) {
      const undo = (list: Skill[]) => list.map(s => (s.id === skill.id ? { ...s, enabled: !enabled } : s));
      set(s => ({ builtin: undo(s.builtin), mine: undo(s.mine) }));
      throw err;
    }
  },

  create: async (name, description, instructions, projectId = null) => {
    const skill = await api<Skill>('/skills', {
      method: 'POST', body: JSON.stringify({ name, description, instructions, project_id: projectId }),
    });
    await get().fetch();
    return skill;
  },

  importArchive: async (file, replace = false, projectId = null) => {
    const form = new FormData();
    form.append('file', file, file.name);
    const q = new URLSearchParams();
    if (replace) q.set('replace', 'true');
    if (projectId) q.set('project_id', projectId);
    const qs = q.toString();
    const skill = await upload<Skill>(`/skills/import${qs ? `?${qs}` : ''}`, form);
    await get().fetch();
    return skill;
  },

  setProject: async (skill, projectId) => {
    const out = await api<Skill>(`/skills/${skill.ref}`, {
      method: 'PUT', body: JSON.stringify({ project_id: projectId }),
    });
    await get().fetch();
    return out;
  },

  versions: async (skill) =>
    (await api<{ versions: SkillVersion[] }>(`/skills/${skill.ref}/versions`)).versions,

  restoreVersion: async (skill, versionId) => {
    const out = await api<Skill>(`/skills/${skill.ref}/restore`, {
      method: 'POST', body: JSON.stringify({ version_id: versionId }),
    });
    await get().fetch();
    return out;
  },

  drafts: async (conversationId) =>
    (await api<{ drafts: SkillDraft[] }>(`/skills/drafts?conversation_id=${encodeURIComponent(conversationId)}`)).drafts,

  saveDraft: async (conversationId, dir, replace, projectId) => {
    const out = await api<Skill>('/skills/from-draft', {
      method: 'POST',
      body: JSON.stringify({ conversation_id: conversationId, dir, replace, project_id: projectId }),
    });
    await get().fetch();
    return out;
  },

  updateSkillMd: async (skill, text) => {
    const out = await api<Skill>(`/skills/${skill.ref}`, {
      method: 'PUT', body: JSON.stringify({ skill_md: text }),
    });
    await get().fetch();
    return out;
  },

  addFiles: async (skill, files, dir) => {
    const form = new FormData();
    for (const f of files) form.append('files', f, f.name);
    const out = await upload<SkillDetail>(`/skills/${skill.ref}/files?dir=${encodeURIComponent(dir)}`, form);
    await get().fetch();
    return out;
  },

  deleteFile: async (skill, path) => {
    const out = await api<SkillDetail>(`/skills/${skill.ref}/files?path=${encodeURIComponent(path)}`, {
      method: 'DELETE',
    });
    await get().fetch();
    return out;
  },

  remove: async (skill) => {
    await api(`/skills/${skill.ref}`, { method: 'DELETE' });
    await get().fetch();
  },
}));

/** The absolute share link of a skill share token. */
export function shareUrl(token: string): string {
  return `${window.location.origin}/skills/shared/${token}`;
}

/** `outputs/skills/<dir>/SKILL.md` keys of a message's result files → draft dirs. */
export function draftDirs(filesUrl: Record<string, string>): string[] {
  const dirs = new Set<string>();
  for (const [path, url] of Object.entries(filesUrl || {})) {
    const m = path.match(/^outputs\/skills\/([^/]+)\/SKILL\.md$/);
    if (m && url) dirs.add(m[1]);
  }
  return [...dirs].sort();
}

/** The skills a turn can pick: the switched-on ones first, a shadowed built-in never. */
export function pickableSkills(builtin: Skill[], mine: Skill[]): Skill[] {
  const all = [...mine, ...builtin.filter(b => !b.shadowed)];
  return all.sort((a, b) => Number(b.enabled) - Number(a.enabled) || a.name.localeCompare(b.name));
}

/** Authenticated download of a skill as a zip (an <a href> can't send the token). */
export async function downloadSkill(skill: Skill): Promise<void> {
  const res = await fetch(`/api/skills/${skill.ref}/download`, { headers: apiHeaders() });
  if (!res.ok) throw new TaskApiError(`下载失败（HTTP ${res.status}）`, res.status);
  const url = URL.createObjectURL(await res.blob());
  const a = document.createElement('a');
  a.href = url;
  a.download = `${skill.name}.zip`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
