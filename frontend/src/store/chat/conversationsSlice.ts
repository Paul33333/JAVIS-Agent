/** The conversation list, the open conversation, and the new-chat draft. */
import type { StateCreator } from 'zustand';
import type { ChatState } from './types';
import type { Conversation, ConversationBatchAction, ConversationBatchResult, Message, Segment, WorkspaceManifest } from '../../types';
import { parseSkillNames, parseTokenUsage } from '../../types';
import { composerFor, composerKey, draftKey, removeDraft, saveDraftNow } from './composerDrafts';
import { parseContentIntoInitialSegments } from './messageUtils';
import { parseServerTime } from '../../utils/messageTime';
import { TURN_CLEARED, apiHeaders, chatStoreApi, generateId, handleAuthFailure, releaseTakeoverOnLeave } from './shared';

/** Conversation-list requests issued / the newest one applied (see
    fetchConversations). */
let listRequested = 0;
let listApplied = 0;

/** Settles when the conversation being loaded by switchConversation is on
    screen (and following its run, if it has one); null when none is loading. */
let conversationLoad: Promise<void> | null = null;
export function pendingConversationLoad(): Promise<void> | null {
  return conversationLoad;
}

export interface ConversationsSlice {
  conversations: Conversation[];
  /** null = a draft: the new-chat page before its first message. A draft
      exists only here — the server-side conversation is created when the
      first message is sent, so abandoned new chats leave nothing behind. */
  currentConversationId: string | null;
  conversationsLoading: boolean;
  /** Project the draft will be filed under once it is sent (/?project=…). */
  draftProjectId: string | null;
  /** The draft just became this conversation (its first send created it):
      ChatPage moves the URL from / to /chat/:id and clears it. */
  adoptedDraftId: string | null;
  /** The open conversation was deleted elsewhere (another tab or device —
      a list refresh no longer has it): its state is already dropped, and
      the app shell moves the page off its dead URL and clears this. */
  removedConversationId: string | null;
  fetchConversations: () => Promise<void>;
  /** `force` reloads even when `id` is already current — a scheduled run
      changed the conversation underneath the page. */
  switchConversation: (id: string, opts?: { force?: boolean }) => Promise<void>;
  deleteConversation: (id: string) => Promise<void>;
  /** Archive / restore / move / delete several conversations (sidebar
      multi-select, drag & drop). Archive, restore and move apply
      optimistically and roll back the ids the server refused; delete waits
      for the server. Throws only when the request itself failed. */
  batchConversations: (action: ConversationBatchAction, ids: string[], projectId?: string | null)
    => Promise<ConversationBatchResult>;
  renameConversation: (id: string, title: string) => Promise<void>;
  togglePin: (id: string, pinned: boolean) => Promise<void>;
  /** Move into a project (or out with null). Applies from the next turn. */
  moveToProject: (id: string, projectId: string | null) => Promise<void>;
  /** Open the new-chat draft (no request — see currentConversationId).
      `projectId` files it under that project when it is sent. */
  enterDraft: (projectId?: string | null) => void;
  clearAdoptedDraft: () => void;
  /** The conversation is on screen: clear its unread dot (server-side state). */
  markSeen: (id: string) => void;
}

export const createConversationsSlice: StateCreator<ChatState, [], [], ConversationsSlice> = (set, get) => ({
  conversations: [],
  currentConversationId: null,
  conversationsLoading: false,
  draftProjectId: null,
  adoptedDraftId: null,
  removedConversationId: null,

  fetchConversations: async () => {
    const seq = ++listRequested;
    // The open conversation, if the list already had it when this request
    // left: missing from the response means it was deleted elsewhere. (Not
    // just "open": a draft adopted mid-request, or a foreign id typed into
    // the URL, was never in the list.)
    const before = get();
    const open = before.currentConversationId;
    const known = !!open && before.conversations.some(c => c.id === open);
    set({ conversationsLoading: true });
    try {
      const res = await fetch('/api/conversations', { headers: apiHeaders() });
      if (handleAuthFailure(res)) return;
      if (res.ok) {
        const data = await res.json();
        // Live events and polls overlap: an older response landing after a
        // newer one would put stale rows back.
        if (seq < listApplied) return;
        listApplied = seq;
        const list: Conversation[] = data.conversations || [];
        set({ conversations: list });
        if (known && get().currentConversationId === open && !list.some(c => c.id === open)) {
          dropConversations([open!]);
          set({ removedConversationId: open });
        }
      }
    } catch (err) {
      console.error('Failed to fetch conversations:', err);
    } finally {
      if (seq === listRequested) set({ conversationsLoading: false });
    }
  },

  switchConversation: async (id: string, opts?: { force?: boolean }) => {
    // If already on this conversation, skip
    if (id === get().currentConversationId && !opts?.force) return;
    // Tracked so a live event can tell "this page is still loading the
    // conversation" from "this page shows it and is not following its run".
    let loaded!: () => void;
    const loading = new Promise<void>(resolve => { loaded = resolve; });
    conversationLoad = loading;
    try {
      // Stop following the current run locally — it continues server-side and
      // this conversation re-attaches to it when the user comes back.
      get().detachStream();
      releaseTakeoverOnLeave(get().currentConversationId, get().desktopControlUrl);

      set({
        messages: [], currentConversationId: id, lastSentFileNames: null, lastReplace: null, retryFiles: [],
        workspace: null, ...TURN_CLEARED, ...composerFor(get(), id),
      });
      try {
        const res = await fetch(`/api/conversations/${id}`, { headers: apiHeaders() });
        if (handleAuthFailure(res)) return;
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        const msgs: Message[] = (data.messages || []).map((m: Record<string, unknown>) => {
          const content = (m.content as string) || '';
          const dbSegments = m.segments as string | undefined;
          let segs: Segment[];
          if (dbSegments && dbSegments !== '[]') {
            try {
              segs = JSON.parse(dbSegments) as Segment[];
            } catch {
              // Fall back to regex parsing if segments JSON is malformed
              segs = parseContentIntoInitialSegments(content);
            }
          } else {
            segs = parseContentIntoInitialSegments(content);
          }
          return {
            id: generateId(),
            role: m.role as Message['role'],
            content,
            segments: segs,
            filesUrl: typeof m.files_url === 'string' ? JSON.parse(m.files_url as string) : (m.files_url || {}),
            picsUrl: typeof m.pics_url === 'string' ? JSON.parse(m.pics_url as string) : (m.pics_url || []),
            isStreaming: false,
            // Both columns are nullable in SQLite, so they arrive as JSON null —
            // normalize to undefined rather than pretending the cast is true.
            searchCount: (m.search_count as number | null) ?? undefined,
            processingTime: (m.processing_time as number | null) ?? undefined,
            // token_usage is a TEXT JSON column (null for pre-token / failed turns).
            tokenUsage: parseTokenUsage((m as Record<string, unknown>).token_usage),
            // Failed turns are persisted flagged — the error and the retry
            // button must survive a refresh.
            error: (m.error as string | null | undefined) || undefined,
            source: (['scheduled', 'event', 'javis_task'] as const).find(v => v === m.source),
            skills: parseSkillNames((m as Record<string, unknown>).skills),
            createdAt: parseServerTime((m as Record<string, unknown>).created_at),
          };
        });

        // Rebuild accumulated files by merging all assistant messages.
        // Each message stores only the files generated in that turn (incremental),
        // so we merge oldest→newest to recover the full set. Later messages
        // overwrite earlier ones for the same path (regenerated file = fresh URL).
        let accFiles: Record<string, string> = {};
        for (const msg of msgs) {
          if (msg.role === 'assistant' && msg.filesUrl) {
            Object.assign(accFiles, msg.filesUrl);
          }
        }

        // Workspace tree from the conversation's snapshot manifest (set by the
        // backend at the end of each successful turn).
        let workspace: WorkspaceManifest | null = null;
        try {
          const rawManifest = data.conversation?.snapshot_manifest;
          const m = typeof rawManifest === 'string' ? JSON.parse(rawManifest) : rawManifest;
          if (m && m.files && Object.keys(m.files).length > 0) {
            workspace = m as WorkspaceManifest;
          }
        } catch { /* malformed manifest — panel just shows empty */ }

        // A turn still running server-side (refresh / tab closed mid-run /
        // switched away and back): add a placeholder and replay the run's
        // events into it from the start, then follow it live.
        const running = data.running === true;
        if (running) {
          msgs.push({
            id: generateId(), role: 'assistant', content: '', segments: [],
            filesUrl: {}, picsUrl: [], isStreaming: true,
          });
        }

        // toolDetail points into the previous conversation's messages — drop it.
        set({ messages: msgs, files: accFiles, currentConversationId: id, workspace, toolDetail: null, toolDetailAuto: false, autoOpenedThisTurn: false });
        if (running) get().resumeRun(id, 0);
      } catch (err) {
        console.error('Failed to switch conversation:', err);
        // Surface it — a deleted/unknown id used to leave a permanently blank page.
        get().setError(
          err instanceof Error && err.message === 'HTTP 404'
            ? '该对话不存在或已被删除'
            : '加载对话失败，请重试'
        );
      }
  
    } finally {
      loaded();
      if (conversationLoad === loading) conversationLoad = null;
    }
  },

  deleteConversation: async (id: string) => {
    try {
      const res = await fetch(`/api/conversations/${id}`, {
        method: 'DELETE',
        headers: apiHeaders(),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      dropConversations([id]);
    } catch (err) {
      console.error('Failed to delete conversation:', err);
    }
  },

  batchConversations: async (action, ids, projectId = null) => {
    const before = new Map(get().conversations.filter(c => ids.includes(c.id)).map(c => [c.id, c]));
    const patch = (c: Conversation): Conversation =>
      action === 'archive' ? { ...c, archived: true, archived_at: new Date().toISOString(), unread: null }
        : action === 'unarchive' ? { ...c, archived: false, archived_at: null }
          : action === 'move' ? { ...c, project_id: projectId }
            : c;
    if (action !== 'delete') {
      set(state => ({ conversations: state.conversations.map(c => (before.has(c.id) ? patch(c) : c)) }));
    }
    const restore = (failedIds: string[]) => {
      if (action === 'delete' || failedIds.length === 0) return;
      set(state => ({
        conversations: state.conversations.map(c => (failedIds.includes(c.id) && before.has(c.id) ? before.get(c.id)! : c)),
      }));
    };
    let res: Response | null = null;
    try {
      res = await fetch('/api/conversations/batch', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...apiHeaders() },
        body: JSON.stringify({ action, ids, ...(action === 'move' ? { project_id: projectId } : {}) }),
      });
    } catch { /* network error: res stays null */ }
    if (!res || !res.ok) {
      if (res) handleAuthFailure(res);
      restore(ids);
      throw new Error(action === 'delete' ? '删除失败，请重试' : '操作失败，请重试');
    }
    const result = (await res.json()) as ConversationBatchResult;
    restore(result.failed.map(f => f.id));
    if (action === 'delete') dropConversations(result.done);
    return result;
  },

  renameConversation: async (id: string, title: string) => {
    try {
      const res = await fetch(`/api/conversations/${id}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...apiHeaders() },
        body: JSON.stringify({ title }),
      });
      if (res.ok) {
        const data = await res.json();
        const updated = data.conversation as Conversation;
        set(state => ({
          conversations: state.conversations.map(c =>
            c.id === id ? { ...c, title: updated.title, updated_at: updated.updated_at } : c
          ),
        }));
      }
    } catch (err) {
      console.error('Failed to rename conversation:', err);
    }
  },

  togglePin: async (id: string, pinned: boolean) => {
    // Optimistic update
    set(state => ({
      conversations: state.conversations.map(c =>
        c.id === id ? { ...c, pinned } : c
      ),
    }));
    try {
      await fetch(`/api/conversations/${id}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...apiHeaders() },
        body: JSON.stringify({ pinned }),
      });
    } catch (err) {
      console.error('Failed to toggle pin:', err);
      // Revert on failure
      set(state => ({
        conversations: state.conversations.map(c =>
          c.id === id ? { ...c, pinned: !pinned } : c
        ),
      }));
    }
  },

  moveToProject: async (id: string, projectId: string | null) => {
    const prev = get().conversations.find(c => c.id === id)?.project_id ?? null;
    const apply = (pid: string | null) => set(state => ({
      conversations: state.conversations.map(c => c.id === id ? { ...c, project_id: pid } : c),
    }));
    apply(projectId);
    const res = await fetch(`/api/conversations/${id}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json', ...apiHeaders() },
      body: JSON.stringify({ project_id: projectId }),
    }).catch(() => null);
    if (!res || !res.ok) {
      apply(prev);
      throw new Error('移动失败');
    }
  },

  enterDraft: (projectId = null) => {
    const st = get();
    // Already on an untouched draft: only the target project can change.
    if (st.currentConversationId === null && st.messages.length === 0 && !st.isStreaming) {
      if (st.draftProjectId !== projectId) set({ draftProjectId: projectId, ...composerFor(st, draftKey(projectId)) });
      return;
    }
    // Leaving a running conversation: detach (the run continues server-side),
    // or its events would keep streaming into the new, empty conversation.
    st.detachStream();
    releaseTakeoverOnLeave(st.currentConversationId, st.desktopControlUrl);
    set({
      currentConversationId: null, draftProjectId: projectId, adoptedDraftId: null,
      messages: [], files: {}, uploadedFileNames: [], lastSentFileNames: null, lastReplace: null, retryFiles: [],
      workspace: null, workspaceOpen: false, toolDetail: null, toolDetailAuto: false,
      ...TURN_CLEARED,
      ...composerFor(st, draftKey(projectId), { reread: st.currentConversationId === null }),
    });
  },

  clearAdoptedDraft: () => set({ adoptedDraftId: null }),

  markSeen: (id: string) => {
    if (get().conversations.some(c => c.id === id && c.unread)) {
      set(state => ({
        conversations: state.conversations.map(c => (c.id === id ? { ...c, unread: null } : c)),
      }));
    }
    fetch(`/api/conversations/${id}/seen`, { method: 'POST', headers: apiHeaders() })
      .catch(() => { /* best-effort — the next visit marks it again */ });
  },
});

/** Every 新对话 entry: open the draft and show it. No request is made — the
    conversation is created by its first send (adoptDraft). */
export function openNewChat(navigate: (to: string) => void, projectId: string | null = null) {
  chatStoreApi().getState().enterDraft(projectId);
  // `/new`, not `/`: in Javis `/` is home, the main line (App HomeRoute).
  navigate(projectId ? `/new?project=${encodeURIComponent(projectId)}` : '/new');
}

/** Sidebar title for a just-created conversation, until the list is
    re-fetched: the rule of the server's db.derive_title (whitespace
    collapsed, then the first 50 characters). */
function draftTitle(question: string): string {
  return Array.from(question.split(/\s+/).filter(Boolean).join(' ')).slice(0, 50).join('');
}

/**
 * First send of a draft: create its server-side conversation and make it the
 * current one (ChatPage then moves the URL to /chat/:id). Returns null when
 * the create failed — the error lands on the turn's placeholder, and a retry
 * comes back here — or when the user left (or stopped) the draft while it was
 * in flight, in which case the just-created conversation is deleted again.
 * The request is deliberately not abortable: an abort could land after the
 * server created the row, leaving an empty conversation nobody knows the id of.
 */
export async function adoptDraft(question: string, signal: AbortSignal): Promise<string | null> {
  const store = chatStoreApi().getState();
  const projectId = store.draftProjectId;
  let conv: Conversation;
  try {
    const res = await fetch('/api/conversations', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...apiHeaders() },
      body: JSON.stringify(projectId ? { title: '', project_id: projectId } : { title: '' }),
    });
    if (handleAuthFailure(res)) return null;
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    conv = (await res.json()).conversation as Conversation;
  } catch (err) {
    // Left meanwhile: whoever aborted reset the state — nothing to report.
    if (!signal.aborted) store.setError(`新建对话失败：${err instanceof Error ? err.message : String(err)}`);
    return null;
  }
  if (signal.aborted || chatStoreApi().getState().currentConversationId !== null) {
    fetch(`/api/conversations/${conv.id}`, { method: 'DELETE', headers: apiHeaders(), keepalive: true })
      .catch(() => { /* best-effort — the startup sweep removes what is left */ });
    return null;
  }
  // The conversation exists, so the turn and its retry own the question: the
  // draft's saved copy goes. What was typed meanwhile stays in the composer,
  // now this conversation's.
  const st = chatStoreApi().getState();
  const userId = st.currentUser?.id;
  if (userId) {
    removeDraft(userId, composerKey(st));
    saveDraftNow(userId, conv.id, { text: st.composerText, skills: st.pendingSkills });
  }
  chatStoreApi().setState(state => ({
    currentConversationId: conv.id,
    adoptedDraftId: conv.id,
    draftProjectId: null,
    // A live-event refresh may have brought the new row in already.
    conversations: [{ ...conv, title: conv.title || draftTitle(question) },
      ...state.conversations.filter(c => c.id !== conv.id)],
  }));
  return conv.id;
}

/** Deleted server-side: drop them from the list, and when the open
    conversation is among them, everything that belonged to it. */
function dropConversations(ids: string[]) {
  if (ids.length === 0) return;
  const { currentConversationId, currentUser, detachStream } = chatStoreApi().getState();
  const isCurrent = !!currentConversationId && ids.includes(currentConversationId);
  if (currentUser) ids.forEach(id => removeDraft(currentUser.id, id));
  // The backend cancels a run still going for it; stop following it too.
  if (isCurrent) detachStream();
  chatStoreApi().setState(state => {
    const stashedFiles = Object.fromEntries(
      Object.entries(state.stashedFiles).filter(([key]) => !ids.includes(key)));
    return {
      conversations: state.conversations.filter(c => !ids.includes(c.id)),
      stashedFiles,
      ...(isCurrent ? {
        currentConversationId: null,
        messages: [],
        files: {},
        uploadedFileNames: [],
        workspace: null,
        workspaceOpen: false,
        toolDetail: null,
        toolDetailAuto: false,
        ...TURN_CLEARED,
        ...composerFor({ ...state, stashedFiles }, draftKey(state.draftProjectId), { discardCurrent: true }),
      } : {}),
    };
  });
}
