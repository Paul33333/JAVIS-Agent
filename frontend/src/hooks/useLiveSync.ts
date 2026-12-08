/**
 * Keeps this tab in step with changes made elsewhere — another tab, another
 * device, an API caller, the scheduler — from the live event stream
 * (store/liveEvents.ts). Mounted once, in the app shell.
 *
 * - `conversations` / `run`: re-read the conversation list (sidebar rows,
 *   spinners, unread dots, titles, archive / project moves).
 * - `run` starting in the conversation on screen that this tab is not
 *   following (sent from another tab, 立即运行 elsewhere, a scheduled fire):
 *   reload it, which re-attaches to the run.
 * - `projects`: re-read the project list.
 * - `workspace`: a finished turn's workspace save is over — files outside
 *   outputs/ can be previewed from the snapshot now.
 * - `hello` / `resync` (connected, or the server dropped a backlog): all of
 *   the above, as of now.
 * - The open conversation deleted elsewhere (the list refresh no longer has
 *   it — chatStore.fetchConversations): leave its dead URL for the draft,
 *   as deleting it here does.
 *
 * `inbox` is TaskNotifier's (it owns the scheduled-run inbox).
 */
import { useEffect } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import { pendingConversationLoad, useChatStore } from '../store/chatStore';
import { useProjectStore } from '../store/projectStore';
import { useMemoryStore } from '../store/memoryStore';
import { useSkillStore } from '../store/skillStore';
import { useMcpStore } from '../store/mcpStore';
import { onLiveEvent, startLiveEvents } from '../store/liveEvents';

// Events come in bursts (a run ends → its seen mark → …); one re-read covers
// a burst.
const REFRESH_DEBOUNCE_MS = 150;

let refreshTimer: ReturnType<typeof setTimeout> | null = null;
let afterRefresh: (() => void)[] = [];

function refreshConversations(then?: () => void) {
  if (then) afterRefresh.push(then);
  if (refreshTimer) clearTimeout(refreshTimer);
  refreshTimer = setTimeout(async () => {
    refreshTimer = null;
    const callbacks = afterRefresh;
    afterRefresh = [];
    await useChatStore.getState().fetchConversations();
    callbacks.forEach(cb => cb());
  }, REFRESH_DEBOUNCE_MS);
}

/** A run is going in the conversation on screen and this tab is not
    following it: bring it up to date, which re-attaches (refreshConversation
    → resumeRun).
    Waits out a load in progress first — that load may attach by itself, or
    may have read the conversation just before the run started. */
async function followRun(convId: string, stillRunning: () => boolean) {
  const load = pendingConversationLoad();
  if (load) await load;
  const st = useChatStore.getState();
  if (st.currentConversationId !== convId || st.isStreaming || st.isRecovering) return;
  if (!stillRunning()) return;
  void st.refreshConversation(convId);
}

export function useLiveSync() {
  const userId = useChatStore(s => s.currentUser?.id);
  const navigate = useNavigate();
  const location = useLocation();

  useEffect(() => (userId ? startLiveEvents(userId) : undefined), [userId]);

  useEffect(() => onLiveEvent(e => {
    switch (e.type) {
      case 'hello':
      case 'resync':
        // A `workspace` event may have been missed; previews wait server-side
        // anyway if a save is still running.
        useChatStore.setState({ workspaceSaving: null });
        refreshConversations(() => {
          const cur = useChatStore.getState().currentConversationId;
          const running = () =>
            !!useChatStore.getState().conversations.find(c => c.id === cur)?.running;
          if (cur && running()) followRun(cur, running);
        });
        if (useProjectStore.getState().loaded) useProjectStore.getState().fetchProjects();
        useSkillStore.getState().refreshIfLoaded();
        useMcpStore.getState().refreshIfLoaded();
        break;
      case 'conversations':
        refreshConversations();
        break;
      case 'run':
        refreshConversations();
        if (e.active && e.conversation_id === useChatStore.getState().currentConversationId) {
          followRun(e.conversation_id, () => true);
        }
        break;
      case 'projects':
        if (useProjectStore.getState().loaded) useProjectStore.getState().fetchProjects();
        break;
      case 'memories':
        useMemoryStore.getState().refreshLoaded();
        break;
      case 'skills':
        useSkillStore.getState().refreshIfLoaded();
        break;
      case 'mcp':
        useMcpStore.getState().refreshIfLoaded();
        break;
      case 'workspace':
        if (useChatStore.getState().workspaceSaving === e.conversation_id) {
          useChatStore.setState({ workspaceSaving: null });
        }
        break;
    }
  }), []);

  const removed = useChatStore(s => s.removedConversationId);
  useEffect(() => {
    if (!removed) return;
    useChatStore.setState({ removedConversationId: null });
    if (location.pathname === `/chat/${removed}`) {
      useChatStore.getState().enterDraft(null);
      navigate('/', { replace: true });
    }
  }, [removed]); // eslint-disable-line react-hooks/exhaustive-deps
}
