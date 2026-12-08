/**
 * A conversation: the main line (home), a task's, or an independent chat.
 *
 * Home wears the day (DayBand) and keeps the desk beside the transcript; any
 * other conversation has one plain header that says what it is.
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { useLocation, useNavigate, useParams, useSearchParams } from 'react-router-dom';
import ChatView from '../components/chat/ChatView';
import ChatInput from '../components/chat/ChatInput';
import ChatHeader, { ChatActions } from '../components/chat/ChatHeader';
import ChatWidthHandles from '../components/chat/ChatWidthHandles';
import HumanRequestBar from '../components/chat/HumanRequestBar';
import ModelBadge from '../components/chat/ModelBadge';
import RunPlanBar from '../components/chat/RunPlanBar';
import RunStatusBar from '../components/chat/RunStatusBar';
import ThinkingBadge from '../components/chat/ThinkingBadge';
import TurnOutline from '../components/chat/TurnOutline';
import WelcomeHero from '../components/chat/WelcomeHero';
import DayBand from '../components/home/DayBand';
import Desk from '../components/home/Desk';
import { PanelRightIcon } from '../components/icons';
import { useDeskLive } from '../store/deskStore';
import { useMainlineForLayout } from '../store/javisStore';
import { useProjectStore } from '../store/projectStore';
import { useChatStore } from '../store/chatStore';

const DESK_KEY = 'javis-desk';

/** Search hit → /chat/:id with { jumpTurn } state: once that conversation's
    messages are on screen, scroll to the turn and flash it. */
function useJumpToTurn(id: string | undefined) {
  const location = useLocation();
  const navigate = useNavigate();
  const messageCount = useChatStore(s => s.messages.length);
  const currentConversationId = useChatStore(s => s.currentConversationId);
  const jumpTurn = (location.state as { jumpTurn?: number } | null)?.jumpTurn;
  useEffect(() => {
    if (jumpTurn == null || !id || currentConversationId !== id || messageCount === 0) return;
    // A turn before the loaded ones is loaded first (this effect runs again
    // once it is: the message count changes).
    const { olderTurns, loadThrough } = useChatStore.getState();
    if (jumpTurn < olderTurns.length) {
      void loadThrough(olderTurns[jumpTurn].dbId);
      return;
    }
    const users = useChatStore.getState().messages.filter(m => m.role === 'user');
    const target = users[Math.min(jumpTurn - olderTurns.length, users.length - 1)];
    // After ChatView's own scroll-to-bottom on load.
    const t = setTimeout(() => {
      const el = target && document.getElementById(`turn-${target.id}`);
      if (el) {
        el.scrollIntoView({ behavior: 'smooth', block: 'start' });
        el.classList.add('search-flash');
        setTimeout(() => el.classList.remove('search-flash'), 1800);
      }
      navigate(location.pathname, { replace: true, state: null });
    }, 120);
    return () => clearTimeout(t);
  }, [jumpTurn, id, currentConversationId, messageCount]); // eslint-disable-line react-hooks/exhaustive-deps
}

export default function ChatPage() {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();

  const currentConversationId = useChatStore(s => s.currentConversationId);
  const switchConversation = useChatStore(s => s.switchConversation);
  const addUserMessage = useChatStore(s => s.addUserMessage);
  const startStream = useChatStore(s => s.startStream);
  const stopStream = useChatStore(s => s.stopStream);
  const sendSteer = useChatStore(s => s.sendSteer);
  const isStreaming = useChatStore(s => s.isStreaming);
  // Never the message list itself: it changes on every streamed token, and the
  // whole page (composer, outline, panels) re-rendered with it.
  const hasMessages = useChatStore(s => s.messages.length > 0);
  const selectedModel = useChatStore(s => s.selectedModel);
  const previewFile = useChatStore(s => s.previewFile);
  const toolDetail = useChatStore(s => s.toolDetail);
  const workspaceOpen = useChatStore(s => s.workspaceOpen);
  const desktopOpen = useChatStore(s => s.desktopOpen);
  const desktopStreamUrl = useChatStore(s => s.desktopStreamUrl);
  const mainlineId = useMainlineForLayout();
  // Without an id this is the new-chat draft (/new, /new?project=…): nothing exists
  // server-side until its first message is sent.
  // ?project= names the project a draft goes into — honoured only for a
  // project that exists (once the list is loaded; until then, as given).
  const [searchParams] = useSearchParams();
  const projectParam = id ? null : searchParams.get('project');
  const draftProject = useProjectStore(
    s => (!projectParam ? null : !s.loaded || s.projects.some(p => p.id === projectParam) ? projectParam : null));
  const adoptedDraftId = useChatStore(s => s.adoptedDraftId);

  useJumpToTurn(id);

  // Empty conversation → centered hero layout (greeting + composer + example
  // tasks); once the first message lands the composer drops to the bottom.
  const isEmpty = !hasMessages;

  // Publishes the composer's top edge as --composer-inset so the floating
  // buttons (turn outline FAB, jump-to-results) can sit above it instead of on
  // top of it. The card grows with the textarea, so observe it rather than
  // guessing a fixed offset. Re-attaches on isEmpty: the hero/bottom layouts
  // render different composer nodes, and a mount-only observer would keep
  // watching the unmounted one.
  const composerRef = useRef<HTMLDivElement>(null);
  // Owns --chat-content-width; ChatWidthHandles publishes the dragged width.
  // A callback ref into state, not useRef: the handles are a child of this
  // column, and a child's layout effect runs before the parent's ref is
  // attached, so a ref object is still null there (docs/architecture/frontend.md).
  const [chatColumnEl, setChatColumnEl] = useState<HTMLDivElement | null>(null);
  useEffect(() => {
    const el = composerRef.current;
    if (!el) return;

    const update = () => {
      const inset = window.innerHeight - el.getBoundingClientRect().top;
      document.documentElement.style.setProperty('--composer-inset', `${Math.round(inset)}px`);
    };
    update();

    const ro = new ResizeObserver(update);
    ro.observe(el);
    window.addEventListener('resize', update);
    return () => {
      ro.disconnect();
      window.removeEventListener('resize', update);
    };
  }, [isEmpty]);

  // Load conversation from DB when URL param changes; no id = the draft.
  useEffect(() => {
    if (id) {
      if (id !== currentConversationId) switchConversation(id);
    } else {
      useChatStore.getState().enterDraft(draftProject);
    }
  }, [id]); // eslint-disable-line react-hooks/exhaustive-deps
  // ?project= resolved once the project list loaded: retarget the draft —
  // unless it was already sent, which must not be reset under the user.
  useEffect(() => {
    const st = useChatStore.getState();
    if (!id && st.currentConversationId === null && st.messages.length === 0) st.enterDraft(draftProject);
  }, [draftProject]); // eslint-disable-line react-hooks/exhaustive-deps

  // The draft's first send created its conversation: give it its URL. Replace,
  // so Back does not return to an empty draft. (Also from a /chat/:id whose
  // conversation was deleted under the page — that URL is dead.)
  useEffect(() => {
    if (!adoptedDraftId) return;
    useChatStore.getState().clearAdoptedDraft();
    if (id !== adoptedDraftId && useChatStore.getState().currentConversationId === adoptedDraftId) {
      navigate(`/chat/${adoptedDraftId}`, { replace: true });
    }
  }, [adoptedDraftId]); // eslint-disable-line react-hooks/exhaustive-deps

  // Page Visibility API — recover after sleep/lock
  useEffect(() => {
    const handleVisibilityChange = () => {
      if (document.visibilityState !== 'visible') return;

      const state = useChatStore.getState();
      if (state.isStreaming || state.isRecovering) return;

      const msgs = state.messages;
      const last = msgs[msgs.length - 1];
      if (
        last &&
        last.role === 'assistant' &&
        last.segments.length > 0 &&
        !last.segments.some(s => s.type === 'answer') &&
        !last.error
      ) {
        if (state.currentConversationId) {
          state.startRecovery(state.currentConversationId);
        }
      }
    };

    document.addEventListener('visibilitychange', handleVisibilityChange);
    return () => document.removeEventListener('visibilitychange', handleVisibilityChange);
  }, []);

  const handleSend = useCallback((content: string) => {
    const st = useChatStore.getState();
    // 编辑 on the last turn's question: this replaces that turn. On an
    // earlier one (or a turn that is no longer last) it is a new turn.
    const edit = st.composerEdit;
    if (edit) st.endEdit();
    if (edit?.replace && st.replaceLastTurn(content, selectedModel, edit)) return;

    addUserMessage(content);
    startStream(content, selectedModel);
  }, [selectedModel, addUserMessage, startStream]);


  const onMainline = !!id && id === mainlineId;
  const panelOpen = !!previewFile || !!toolDetail || workspaceOpen || (desktopOpen && !!desktopStreamUrl);
  const [deskOn, setDeskOn] = useState(() => {
    try { return localStorage.getItem(DESK_KEY) !== '0'; } catch { return true; }
  });
  const toggleDesk = () => setDeskOn(v => {
    try { localStorage.setItem(DESK_KEY, v ? '0' : '1'); } catch { /* not remembered */ }
    return !v;
  });

  const [deskSheet, setDeskSheet] = useState(false);
  useEffect(() => { setDeskSheet(false); }, [id]);
  // Wide: the desk is a column, remembered. Otherwise it comes over the page.
  const onDesk = () => (window.matchMedia('(min-width: 1280px)').matches ? toggleDesk() : setDeskSheet(v => !v));

  const composer = (
    <ChatInput
      onSend={handleSend}
      onStop={stopStream}
      onSteer={sendSteer}
      isStreaming={isStreaming}
      disabled={false}
      modelBadge={<><ModelBadge /><ThinkingBadge /></>}
    />
  );

  return (
    <div className="flex-1 flex flex-col min-h-0 min-w-0">
      {onMainline && <MainlineHead deskOn={deskOn} onToggleDesk={onDesk} panelOpen={panelOpen} />}
      <div className="flex-1 flex min-h-0 min-w-0">
        <div ref={setChatColumnEl} className="relative flex-1 flex flex-col min-h-0 min-w-0">
          {!onMainline && <ChatHeader id={id} />}

          <div className="flex-1 chat-column-width w-full mx-auto px-4 flex flex-col min-h-0">
            {isEmpty ? (
              /* Scroll container + min-h-full (not h-full + justify-center
                 alone): content taller than the viewport would overflow above
                 the scroll origin and become unreachable (landscape phones,
                 open keyboard). */
              <div className="flex-1 overflow-y-auto min-h-0">
                <div className="min-h-full flex flex-col justify-center pt-6 pb-[12vh]">
                  <WelcomeHero>
                    <div ref={composerRef} className="w-full">
                      <RunStatusBar />
                      <HumanRequestBar />
                      {composer}
                    </div>
                  </WelcomeHero>
                </div>
              </div>
            ) : (
              <>
                <ChatView />
                <div ref={composerRef} className="relative pb-3 md:pb-5">
                  {/* The transcript dissolves into the composer instead of being
                      cut mid-line at its edge; ChatView's bottom padding is at
                      least this tall, so a fully scrolled transcript is clear. */}
                  <div className="pointer-events-none absolute bottom-full inset-x-0 h-8 bg-gradient-to-t from-page to-transparent" aria-hidden="true" />
                  <RunPlanBar />
                  <RunStatusBar />
                  <HumanRequestBar />
                  {composer}
                </div>
              </>
            )}
          </div>

          <ChatWidthHandles container={chatColumnEl} />
          <TurnOutline isStreaming={isStreaming} panelOpen={panelOpen || onMainline} container={chatColumnEl} />
        </div>
        {onMainline && deskOn && !panelOpen && (
          <div className="hidden xl:block w-[320px] flex-shrink-0 border-l border-line bg-panel">
            <Desk />
          </div>
        )}
        {onMainline && deskSheet && (
          <div className="xl:hidden fixed inset-0 z-40 bg-black/40 animate-fade-in" onClick={() => setDeskSheet(false)}>
            <div className="absolute inset-y-0 right-0 w-[340px] max-w-[88vw] bg-panel shadow-2xl" onClick={e => e.stopPropagation()}>
              <Desk />
            </div>
          </div>
        )}
      </div>
    </div>
  );
}

/** Its own component: the day's data must not re-render the transcript. */
function MainlineHead({ deskOn, onToggleDesk, panelOpen }: { deskOn: boolean; onToggleDesk: () => void; panelOpen: boolean }) {
  useDeskLive();
  return (
    <DayBand actions={
      <div className="on-sky flex items-center gap-0.5">
        <ChatActions />
        <button onClick={onToggleDesk} disabled={panelOpen} aria-label="案头" title={panelOpen ? '关掉右侧面板后可看案头' : '案头：等你的、在办的、接下来的'}
                className={`icon-btn hit ${deskOn ? 'xl:!bg-white/15 xl:!text-white' : ''}`}>
          <PanelRightIcon className="w-[17px] h-[17px]" />
        </button>
      </div>
    } />
  );
}
