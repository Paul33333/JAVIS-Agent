/** Composer, user name, and the right-side panel slot (preview / desktop / tool detail / workspace). */
import type { StateCreator } from 'zustand';
import type { ChatState } from './types';
import type { Message, WorkspaceManifest } from '../../types';

/** Which sub-agent of the selected tool call the panel should show (a click
    on its line in the feed / its name in the status bar). `n` makes a repeat
    click on the same selection count. */
export interface SubagentFocus {
  messageId: string;
  toolIndex: number;
  /** trace agent id (feed line) … */
  agent?: string;
  /** … or its name (a background job, known by name only) */
  name?: string;
  n: number;
}

/** Is this step the streaming message's newest, still-running tool call?
    Opening exactly that one means "watch the run" (跟随最新); anything else
    means "inspect this step". */
function isRunningLatest(messages: Message[], messageId: string, toolIndex: number): boolean {
  const m = messages.find(x => x.id === messageId);
  if (!m || !m.isStreaming) return false;
  const calls = m.segments.filter(s => s.type === 'tool_call');
  const last = calls[calls.length - 1];
  if (!last || (last.toolIndex ?? 0) !== toolIndex) return false;
  return !m.segments.some(s => s.type === 'tool_resp' && (s.toolIndex ?? 0) === toolIndex);
}

let focusSeq = 0;

const AUTO_OPEN_KEY = 'dra-tool-panel-auto-open';

/** Auto-open is on by default; closing an auto-opened panel opts out for good. */
function readAutoOpenPref(): boolean {
  try { return localStorage.getItem(AUTO_OPEN_KEY) !== '0'; } catch { return true; }
}

/** 编辑 on a user message, from the click until it is sent or cancelled.
    The last turn's question is replaced on send (the server deletes that
    turn, db.find_replace_target); an earlier one is only loaded into the
    composer and goes out as a new turn — the workspace cannot be rolled back
    past the turns after it. */
export interface ComposerEdit {
  messageId: string;
  /** The last turn: sending replaces it instead of adding a turn. */
  replace: boolean;
  /** Its text as it was sent: the server checks the turn is still this one. */
  original: string;
  /** Its attachments, sent again with the replacement (name → chip URL, ''
      for a plain file). The user can drop them. Empty when not replacing. */
  keepFiles: Record<string, string>;
  /** The composer before 编辑 — 取消 brings it back. */
  prev: { text: string; skills: string[] };
}

export interface UiSlice {
  userName: string;
  /** One-shot: fill the composer and focus it (编辑, an example task). */
  composerDraft: string | null;
  /** What the composer is editing (编辑 on a user message), if anything. */
  composerEdit: ComposerEdit | null;
  /** The open conversation's unsent text (composerDrafts.ts keeps the others'). */
  composerText: string;
  /** Other conversations' unsent attachments, by composerKey. This tab only. */
  stashedFiles: Record<string, File[]>;
  previewFile: { name: string; url: string } | null;
  /** Tool step selected for the right-side detail panel */
  toolDetail: { messageId: string; toolIndex: number } | null;
  /** The current toolDetail was opened by the agent (auto/follow), not by a click */
  toolDetailAuto: boolean;
  /** 跟随最新: the panel advances to each new step. Decided together with the
      selection (openToolDetail), never in a later effect — that race snapped
      a click on an older step straight back to the newest one. */
  toolDetailFollow: boolean;
  subagentFocus: SubagentFocus | null;
  /** User preference: open the detail panel on a turn's first tool call */
  autoOpenToolDetail: boolean;
  /** Already auto-opened for the running turn — only the first call claims the slot */
  autoOpenedThisTurn: boolean;
  /** Live sandbox workspace tree (workspace_update SSE / snapshot manifest) */
  workspace: WorkspaceManifest | null;
  workspaceOpen: boolean;
  /** Live view-only VNC stream of the turn's desktop sandbox (computer use).
      The URL carries its password — a credential: it rides the desktop_stream
      SSE event only, lives for the turn, and is cleared on complete/error/
      stop/conversation switch. Rendered solely as an iframe src. */
  desktopStreamUrl: string | null;
  desktopOpen: boolean;
  setComposerDraft: (text: string | null) => void;
  setComposerText: (text: string) => void;
  /** 编辑 on a user message: its text and skills into the composer. Not
      while a turn runs — sending then goes to the running agent. */
  startEdit: (message: Message) => void;
  /** 取消: the composer goes back to what it held before 编辑. */
  cancelEdit: () => void;
  /** Sent: the edit is over, the composer keeps whatever it now holds. */
  endEdit: () => void;
  dropKeptFile: (name: string) => void;
  setUserName: (name: string) => void;
  openPreview: (name: string, url: string) => void;
  closePreview: () => void;
  openToolDetail: (messageId: string, toolIndex: number, source?: 'user' | 'follow',
                   focus?: { agent?: string; name?: string }) => void;
  /** The 跟随最新 switch, and "the user is inspecting something now" (off). */
  setToolDetailFollow: (on: boolean) => void;
  maybeAutoOpenToolDetail: (toolIndex: number) => void;
  setAutoOpenToolDetail: (on: boolean) => void;
  closeToolDetail: () => void;
  openWorkspace: () => void;
  toggleWorkspace: () => void;
  closeWorkspace: () => void;
  openDesktop: () => void;
  toggleDesktop: () => void;
  closeDesktop: () => void;
}

export const createUiSlice: StateCreator<ChatState, [], [], UiSlice> = (set, get) => ({
  userName: typeof localStorage !== 'undefined' ? localStorage.getItem('dra-user-name') || '' : '',
  composerDraft: null,
  composerEdit: null,
  composerText: '',
  stashedFiles: {},
  previewFile: null,
  toolDetail: null,
  toolDetailAuto: false,
  toolDetailFollow: false,
  subagentFocus: null,
  autoOpenToolDetail: readAutoOpenPref(),
  autoOpenedThisTurn: false,
  workspace: null,
  workspaceOpen: false,
  desktopStreamUrl: null,
  desktopOpen: false,

  setComposerDraft: (text: string | null) => {
    set({ composerDraft: text });
  },

  setComposerText: (text: string) => {
    set({ composerText: text });
  },

  startEdit: (message: Message) => {
    const st = get();
    if (st.isStreaming || message.role !== 'user') return;
    let lastUser: Message | undefined;
    for (let i = st.messages.length - 1; i >= 0 && !lastUser; i--) {
      if (st.messages[i].role === 'user') lastUser = st.messages[i];
    }
    const replace = lastUser?.id === message.id;
    set({
      composerEdit: {
        messageId: message.id,
        replace,
        original: message.content,
        keepFiles: replace ? { ...(message.filesUrl || {}) } : {},
        // A second 编辑 keeps the first one's: 取消 restores what the user had.
        prev: st.composerEdit?.prev ?? { text: st.composerText, skills: st.pendingSkills },
      },
      composerDraft: message.content,
      // Exactly this turn's skills — none when it had none.
      pendingSkills: message.skills ? [...message.skills] : [],
    });
  },

  cancelEdit: () => {
    const edit = get().composerEdit;
    if (!edit) return;
    set({ composerEdit: null, composerDraft: edit.prev.text, pendingSkills: edit.prev.skills });
  },

  endEdit: () => {
    set({ composerEdit: null });
  },

  dropKeptFile: (name: string) => {
    const edit = get().composerEdit;
    if (!edit || !(name in edit.keepFiles)) return;
    const keepFiles = { ...edit.keepFiles };
    delete keepFiles[name];
    set({ composerEdit: { ...edit, keepFiles } });
  },

  setUserName: (name: string) => {
    try { localStorage.setItem('dra-user-name', name); } catch { /* ignore */ }
    set({ userName: name });
  },

  openPreview: (name: string, url: string) => {
    set({ previewFile: { name, url } });
  },

  closePreview: () => {
    set({ previewFile: null });
  },

  openToolDetail: (messageId: string, toolIndex: number, source = 'user', focus) => {
    // Shares the right-side slot with FilePreview — the newest request wins
    // (the tool panel returns when the preview closes; the workspace panel
    // hides, not unmounts, underneath either, as before).
    // A click means the user is driving now, so it drops the "auto" flag and
    // a later close is just a close; follow-mode advances keep it. A click on
    // the running newest step (re)arms following, any other click ends it;
    // naming a sub-agent is inspecting, so it ends it too.
    set(state => ({
      toolDetail: { messageId, toolIndex },
      previewFile: null,
      desktopOpen: false,
      toolDetailAuto: source === 'follow' ? state.toolDetailAuto : false,
      toolDetailFollow: source === 'follow'
        || (!focus && isRunningLatest(state.messages, messageId, toolIndex)),
      subagentFocus: focus && (focus.agent || focus.name)
        ? { messageId, toolIndex, ...focus, n: ++focusSeq }
        : source === 'follow' ? state.subagentFocus : null,
    }));
  },

  setToolDetailFollow: (on: boolean) => {
    if (get().toolDetailFollow !== on) set({ toolDetailFollow: on });
  },

  /**
   * Opens the detail panel on the running turn's *first* tool call, so the
   * panel is already showing what the agent is doing without a click. Bails
   * out on every deliberate signal to the contrary: the user opted out, a
   * panel they opened themselves is in the slot, or there is no room (mobile
   * renders this full-screen, which would hijack the whole viewport).
   */
  maybeAutoOpenToolDetail: (toolIndex: number) => {
    const s = get();
    if (!s.autoOpenToolDetail || s.autoOpenedThisTurn || !s.isStreaming) return;
    if (s.previewFile || s.workspaceOpen) return;
    // The live desktop window outranks the tool panel — don't steal its slot.
    if (s.desktopOpen && s.desktopStreamUrl) return;
    if (typeof window !== 'undefined' && window.innerWidth < 1024) return;
    // Free slot, or our own auto-opened selection left over from an earlier
    // turn (stale — the panel would be showing a finished step).
    const last = s.messages[s.messages.length - 1];
    if (!last || last.role !== 'assistant') return;
    if (s.toolDetail && !(s.toolDetailAuto && s.toolDetail.messageId !== last.id)) return;

    set({
      toolDetail: { messageId: last.id, toolIndex },
      toolDetailAuto: true,
      toolDetailFollow: true,
      subagentFocus: null,
      autoOpenedThisTurn: true,
    });
  },

  setAutoOpenToolDetail: (on: boolean) => {
    try { localStorage.setItem(AUTO_OPEN_KEY, on ? '1' : '0'); } catch { /* ignore */ }
    set({ autoOpenToolDetail: on });
  },

  closeToolDetail: () => {
    // Dismissing a panel the agent opened is the opt-out gesture: remember it
    // rather than re-stealing the slot on the next turn. Closing one the user
    // opened themselves carries no such meaning.
    if (get().toolDetail && get().toolDetailAuto) {
      get().setAutoOpenToolDetail(false);
    }
    set({ toolDetail: null, toolDetailAuto: false, toolDetailFollow: false, subagentFocus: null });
  },

  /**
   * Explicitly claims the right-side slot. The panel renders *under*
   * FilePreview/ToolDetailPanel (hidden, so its expansion state survives a
   * preview round-trip), so just flipping the flag left a click on 工作区 with
   * no visible effect whenever something was already in the slot. A deliberate
   * open wins, exactly as openToolDetail already clears previewFile.
   * toolDetail is cleared directly rather than via closeToolDetail(): opening
   * the workspace is not the "stop auto-opening" gesture.
   */
  openWorkspace: () => {
    set({
      workspaceOpen: true, previewFile: null, toolDetail: null,
      toolDetailAuto: false, desktopOpen: false,
    });
  },

  toggleWorkspace: () => {
    const s = get();
    const visible = s.workspaceOpen && !s.previewFile && !s.toolDetail;
    if (visible) set({ workspaceOpen: false });
    else get().openWorkspace();
  },

  closeWorkspace: () => {
    set({ workspaceOpen: false });
  },

  openDesktop: () => {
    // No URL to show (stream ended, or never started this turn) → no-op.
    // An explicit open must clear what OUTRANKS it (FilePreview) — otherwise
    // the 桌面 button silently does nothing while a preview holds the slot.
    // The tool selection is kept: it sits beneath and returns on close.
    const s = get();
    if (!s.desktopStreamUrl) return;
    set({ desktopOpen: true, previewFile: null });
  },

  toggleDesktop: () => {
    const s = get();
    if (s.desktopOpen && s.desktopStreamUrl && !s.previewFile) {
      set({ desktopOpen: false });
    } else {
      get().openDesktop();
    }
  },

  closeDesktop: () => {
    // The stream (and its password) lives on until the turn ends — only the
    // window closes, so the top-bar 桌面 button can reopen it mid-run.
    set({ desktopOpen: false });
  },
});
