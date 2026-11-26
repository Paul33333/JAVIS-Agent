import { createContext } from 'react';

/**
 * Answers name the files they produced — "报告已保存到 `outputs/report.md`" —
 * and those references should open the file, not send the user hunting for
 * its card. Matching is against files that provably exist, never a guess from
 * the text: an answer's inline code is mostly NOT a file (`torch.mm`,
 * `v0.5.20`, `config.json` of some upstream repo), so a pattern match on
 * "looks like a path" would turn half the code spans into dead links.
 */
export interface FileRef {
  /** Workspace-relative path (the key FilePreview / WorkspacePanel use) */
  path: string;
  url: string;
}

export type FileResolver = (ref: string) => FileRef | null;

export const FileRefContext = createContext<FileResolver | null>(null);

/** Sandbox folder user uploads land in (`config.sandbox_upload_dir`). */
export const UPLOAD_DIR = 'upload/';

/**
 * A turn's `filesUrl` also carries that turn's uploads (`upload/<name>`): its
 * keys double as the `prior_files` restore manifest, so the backend keeps them
 * there. They are inputs, not results — the user's message already shows them
 * as attachments — so result cards leave them out. Their URL is not a link
 * either (a private-bucket identifier the restore presigns), so previews of
 * an upload go through /workspace-file like any other non-deliverable.
 */
export function resultFiles(filesUrl: Record<string, string> | undefined): Record<string, string> {
  const out: Record<string, string> = {};
  for (const [path, url] of Object.entries(filesUrl || {})) {
    if (!path.startsWith(UPLOAD_DIR)) out[path] = url;
  }
  return out;
}

/** `/home/user/outputs/a.md`, `./outputs/a.md`, `file:///home/user/…` and
    `outputs/a.md#L3` all name the same workspace file. */
export function normalizeRef(ref: string): string {
  let s = ref.trim();
  try { s = decodeURI(s); } catch { /* keep as-is */ }
  s = s.replace(/^file:\/\//, '').replace(/[?#].*$/, '');
  s = s.replace(/^\/home\/user\//, '').replace(/^(\.\/)+/, '');
  return s;
}

/**
 * Exact workspace paths resolve against everything known to exist: this
 * turn's deliverables, all OSS-backed files of the conversation, and the
 * workspace manifest (served from the snapshot via /workspace-file). A bare
 * filename resolves only against OSS-backed files (deliverables/uploads) and
 * only when exactly one has that name — the manifest also holds cloned repos
 * and scratch dirs, where `config.py` is ambiguous by nature.
 */
export function buildFileResolver(
  turnFiles: Record<string, string> | undefined,
  allFiles: Record<string, string>,
  manifest: Record<string, unknown> | undefined,
  conversationId: string | null,
): FileResolver | null {
  const oss: Record<string, string> = { ...allFiles, ...(turnFiles || {}) };
  const ossPaths = Object.keys(oss).filter(p => oss[p]);
  const manifestPaths = manifest ? Object.keys(manifest) : [];
  if (ossPaths.length === 0 && manifestPaths.length === 0) return null;

  const manifestSet = new Set(manifestPaths);
  const byBase = new Map<string, string[]>();
  for (const p of ossPaths) {
    const base = p.slice(p.lastIndexOf('/') + 1);
    const list = byBase.get(base);
    if (list) list.push(p); else byBase.set(base, [p]);
  }

  const toRef = (path: string): FileRef | null => {
    if (oss[path]) return { path, url: oss[path] };
    if (manifestSet.has(path) && conversationId) {
      return { path, url: `/api/workspace-file/${conversationId}?path=${encodeURIComponent(path)}` };
    }
    return null;
  };

  return (ref: string) => {
    const path = normalizeRef(ref);
    if (!path) return null;
    const exact = toRef(path);
    if (exact) return exact;
    if (path.includes('/')) return null;
    const hits = byBase.get(path);
    return hits && hits.length === 1 ? toRef(hits[0]) : null;
  };
}

/**
 * The Javis main line names a task's file `tasks/<id>/<path>` (javis.md
 * §P3.19); that name opens the task's ORIGINAL, from the task's own
 * conversation — the main line's `tasks/<id>/` holds only reading copies.
 * `lookup(taskId, path)` answers the task's conversation id when the file is
 * known to exist (a reading copy in the main line's manifest, or one of the
 * task's result files); anything else falls through to `base`.
 */
const TASK_REF = /^tasks\/([0-9a-f]{6,32})\/(.+)$/;

export function withTaskFiles(
  base: FileResolver | null,
  lookup: (taskId: string, path: string) => string | null,
): FileResolver {
  return (ref: string) => {
    const m = TASK_REF.exec(normalizeRef(ref));
    const conv = m ? lookup(m[1], m[2]) : null;
    if (m && conv) {
      return { path: m[2], url: `/api/workspace-file/${conv}?path=${encodeURIComponent(m[2])}` };
    }
    return base ? base(ref) : null;
  };
}
