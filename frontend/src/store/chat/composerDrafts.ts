/**
 * Each conversation's unsent composer content. The store holds the open
 * conversation's text / skills / files; this module keeps the rest:
 * text + skills in localStorage (one entry per conversation, so tabs editing
 * different conversations never overwrite each other), files in
 * `stashedFiles` for this tab only (a File cannot be stored).
 */
import type { ChatState } from './types';
import { chatStoreApi } from './shared';

export interface ComposerDraft {
  text: string;
  skills: string[];
}

const PREFIX = 'dra-composer-draft:';
const MAX_DRAFTS_PER_USER = 50;
const WRITE_DELAY_MS = 300;
const EMPTY: ComposerDraft = { text: '', skills: [] };

const userPrefix = (userId: string) => `${PREFIX}${userId}:`;
const entryKey = (userId: string, key: string) => `${userPrefix(userId)}${key}`;
const isEmpty = (draft: ComposerDraft) => !draft.text && draft.skills.length === 0;

/** Typed, not written yet: writing on every keystroke would stall a long prompt. */
const unwritten = new Map<string, { userId: string; draft: ComposerDraft }>();
/** What localStorage refused (quota, private mode): kept for this tab. */
const refused = new Map<string, ComposerDraft>();
let writeTimer: ReturnType<typeof setTimeout> | null = null;

function savedAt(entry: string): number {
  try {
    return Number(JSON.parse(localStorage.getItem(entry) ?? '{}').at) || 0;
  } catch {
    return 0;
  }
}

function userEntries(userId: string): string[] {
  const prefix = userPrefix(userId);
  const entries: string[] = [];
  for (let i = 0; i < localStorage.length; i++) {
    const entry = localStorage.key(i);
    if (entry?.startsWith(prefix)) entries.push(entry);
  }
  return entries;
}

function write(userId: string, entry: string, draft: ComposerDraft) {
  refused.delete(entry);
  try {
    if (isEmpty(draft)) {
      localStorage.removeItem(entry);
      return;
    }
    const added = localStorage.getItem(entry) === null;
    localStorage.setItem(entry, JSON.stringify({ ...draft, at: Date.now() }));
    if (added) {
      userEntries(userId)
        .map(e => [e, savedAt(e)] as const)
        .sort((a, b) => b[1] - a[1])
        .slice(MAX_DRAFTS_PER_USER)
        .forEach(([e]) => localStorage.removeItem(e));
    }
  } catch {
    if (!isEmpty(draft)) refused.set(entry, draft);
  }
}

export function flushDrafts() {
  if (writeTimer) clearTimeout(writeTimer);
  writeTimer = null;
  const batch = [...unwritten];
  unwritten.clear();
  for (const [entry, { userId, draft }] of batch) write(userId, entry, draft);
}

/** Write soon (the composer's keystrokes). */
export function saveDraft(userId: string, key: string, draft: ComposerDraft) {
  unwritten.set(entryKey(userId, key), { userId, draft });
  if (!writeTimer) writeTimer = setTimeout(flushDrafts, WRITE_DELAY_MS);
}

/** Write now; replaces a write still waiting for this draft. */
export function saveDraftNow(userId: string, key: string, draft: ComposerDraft) {
  const entry = entryKey(userId, key);
  unwritten.delete(entry);
  write(userId, entry, draft);
}

export function removeDraft(userId: string, key: string) {
  saveDraftNow(userId, key, EMPTY);
}

export function readDraft(userId: string, key: string): ComposerDraft {
  flushDrafts();
  const entry = entryKey(userId, key);
  const kept = refused.get(entry);
  if (kept) return kept;
  try {
    const raw = localStorage.getItem(entry);
    if (!raw) return EMPTY;
    const { text, skills } = JSON.parse(raw);
    return {
      text: typeof text === 'string' ? text : '',
      skills: Array.isArray(skills) ? skills.filter((s): s is string => typeof s === 'string') : [],
    };
  } catch {
    return EMPTY;
  }
}

export function clearUserDrafts(userId: string) {
  flushDrafts();
  const prefix = userPrefix(userId);
  for (const entry of refused.keys()) {
    if (entry.startsWith(prefix)) refused.delete(entry);
  }
  try {
    userEntries(userId).forEach(entry => localStorage.removeItem(entry));
  } catch { /* nothing stored, then */ }
}

// The tab may never come back (closed, or discarded by a phone's browser).
if (typeof window !== 'undefined') {
  window.addEventListener('pagehide', flushDrafts);
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') flushDrafts();
  });
}

/** The new-chat page's key; each project's new chat has its own. */
export function draftKey(projectId: string | null): string {
  return projectId ? `new:${projectId}` : 'new';
}

export function composerKey(st: Pick<ChatState, 'currentConversationId' | 'draftProjectId'>): string {
  return st.currentConversationId ?? draftKey(st.draftProjectId);
}

/**
 * State patch for showing `nextKey`'s composer: the open one's files are put
 * aside (its text and skills are already saved) and `nextKey`'s come back.
 * `reread` reloads even the same key: a draft that was sent and never became
 * a conversation holds its question in storage, not in the store.
 * `discardCurrent` is for a conversation that no longer exists.
 */
export function composerFor(
  st: ChatState,
  nextKey: string,
  opts: { reread?: boolean; discardCurrent?: boolean } = {},
): Partial<ChatState> {
  const key = composerKey(st);
  if (key === nextKey && !opts.reread) return {};
  const stash = { ...st.stashedFiles };
  delete stash[key];
  if (st.pendingFiles.length > 0 && !opts.discardCurrent) stash[key] = st.pendingFiles;
  const files = stash[nextKey] ?? [];
  delete stash[nextKey];
  const userId = st.currentUser?.id;
  const draft = userId ? readDraft(userId, nextKey) : EMPTY;
  // An edit belongs to the conversation it was started in.
  return { composerText: draft.text, pendingSkills: draft.skills, pendingFiles: files, stashedFiles: stash,
           composerEdit: null };
}

/**
 * The one place the open composer is saved (subscribed to the store): any
 * change of its text or skills, by whichever slice. A change of conversation
 * is not an edit — composerFor loaded what is already saved, and adoptDraft
 * moves the entry itself. A user arriving restores what they left, unless
 * they already typed something.
 */
export function syncComposerDraft(st: ChatState, prev: ChatState) {
  const userId = st.currentUser?.id;
  if (userId !== prev.currentUser?.id) {
    if (userId && !st.composerText && st.pendingSkills.length === 0) {
      const draft = readDraft(userId, composerKey(st));
      if (!isEmpty(draft)) chatStoreApi().setState({ composerText: draft.text, pendingSkills: draft.skills });
    }
    return;
  }
  if (!userId) return;
  if (st.composerText === prev.composerText && st.pendingSkills === prev.pendingSkills) return;
  const key = composerKey(st);
  if (key !== composerKey(prev)) return;
  saveDraft(userId, key, { text: st.composerText, skills: st.pendingSkills });
}
