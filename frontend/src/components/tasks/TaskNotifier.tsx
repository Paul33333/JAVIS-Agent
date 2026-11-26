/**
 * Scheduled-run notifications. Mounted once in the app shell:
 *
 * - reads GET /scheduled-tasks/inbox (unread finished runs + runs in flight),
 *   which also drives the sidebar badge — whenever the live event stream says
 *   the inbox changed (store/liveEvents.ts), or every POLL_MS while it is not
 *   connected;
 * - when the in-flight set changes (the scheduler started or finished a run
 *   while the user was elsewhere) refreshes the task list — and, without live
 *   events, the conversation list, so the new conversation and its spinner
 *   appear without a reload (live, the run's own events do that);
 * - toasts each run that finished since the page loaded, and raises a system
 *   notification as well when the tab is in the background (opt-in);
 * - marks a run read as soon as its conversation is on screen.
 *
 * The first poll only seeds what is "already known": results that finished
 * while the user was away are announced by the badge, not by a burst of toasts.
 *
 * Ordinary (non-scheduled) research turns get the same toast when one the
 * user left running finishes while they are elsewhere: the conversation list
 * flips it from `running` to `unread` (the sidebar dot).
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useLocation, useNavigate } from 'react-router-dom';
import { useChatStore } from '../../store/chatStore';
import { useTaskStore } from '../../store/taskStore';
import { onLiveEvent, useLiveStore } from '../../store/liveEvents';
import type { Conversation, TaskRun } from '../../types';
import { RunStatusIcon } from './TaskBits';
import { XIcon } from '../icons';

const POLL_MS = 20_000;
const TOAST_MS = 12_000;

interface Toast {
  key: string;
  status: 'succeeded' | 'failed';
  headline: string;
  body: string;
  conversationId: string | null;
  /** Scheduled-run toasts: marked read on open, and the fallback target. */
  run?: TaskRun;
}

function runToast(run: TaskRun): Toast {
  const name = run.task_name ? `「${run.task_name}」` : '';
  const ok = run.status === 'succeeded';
  return {
    key: `run-${run.id}`, status: ok ? 'succeeded' : 'failed',
    headline: ok ? `定时任务${name}已完成` : `定时任务${name}运行失败`,
    body: (ok ? run.answer_preview : run.error) || '',
    conversationId: run.conversation_id, run,
  };
}

function conversationToast(c: Conversation): Toast {
  const ok = c.unread !== 'failed';
  // The title goes in the (2-line) body: in the 1-line headline a long one
  // truncated the part that matters — whether it finished.
  const title = `「${c.title || '新对话'}」`;
  return {
    key: `conv-${c.id}-${Date.now()}`, status: ok ? 'succeeded' : 'failed',
    headline: ok ? '研究已完成' : '研究运行失败',
    body: ok ? `${title}的结果已保存，点击查看。` : `${title}这一轮没有完成，可以打开对话重试。`,
    conversationId: c.id,
  };
}

export default function TaskNotifier() {
  const fetchInbox = useTaskStore(s => s.fetchInbox);
  const markRead = useTaskStore(s => s.markRead);
  const unread = useTaskStore(s => s.inbox.unread);
  const navigate = useNavigate();
  const location = useLocation();
  const [toasts, setToasts] = useState<Toast[]>([]);
  const known = useRef<Set<number> | null>(null);
  const runningIds = useRef<Set<number>>(new Set());
  // Runs this page was seen following live — their end needs no reload.
  const followed = useRef<Set<number>>(new Set());
  const pathRef = useRef(location.pathname);
  pathRef.current = location.pathname;

  const dismiss = useCallback((key: string) => setToasts(ts => ts.filter(t => t.key !== key)), []);

  const open = useCallback((toast: Toast) => {
    dismiss(toast.key);
    if (toast.run) markRead({ run_ids: [toast.run.id] });
    navigate(toast.conversationId ? `/chat/${toast.conversationId}` : `/tasks/${toast.run?.task_id}`);
  }, [dismiss, markRead, navigate]);

  const announce = useCallback((items: Toast[]) => {
    if (!items.length) return;
    setToasts(ts => [...items, ...ts].slice(0, 3));
    if (document.visibilityState !== 'visible' && 'Notification' in window && Notification.permission === 'granted') {
      for (const t of items) {
        try {
          const n = new Notification(t.headline, { body: t.body.slice(0, 140), tag: `dra-${t.key}` });
          n.onclick = () => { window.focus(); open(t); n.close(); };
        } catch { /* some browsers only allow notifications from a service worker */ }
      }
    }
  }, [open]);
  const announceRef = useRef(announce);
  announceRef.current = announce;

  // Ordinary turns finishing in the background: running → unread in the
  // conversation list. Scheduled conversations are announced by the inbox.
  useEffect(() => useChatStore.subscribe((state, prev) => {
    if (state.conversations === prev.conversations) return;
    const before = new Map(prev.conversations.map(c => [c.id, c]));
    const onScreen = (id: string) =>
      document.visibilityState === 'visible' && pathRef.current === `/chat/${id}`;
    const done = state.conversations.filter(c =>
      before.get(c.id)?.running && !c.running && c.unread && !c.scheduled_task_id && !onScreen(c.id));
    announceRef.current(done.map(conversationToast));
  }), []);

  const pollRef = useRef<() => void>(() => {});
  useEffect(() => {
    let stopped = false;
    const poll = async () => {
      const inbox = await fetchInbox();
      if (!inbox || stopped) return;
      // Live, the conversation list and a run in the conversation on screen
      // are kept current by the runs' own events (useLiveSync).
      const live = useLiveStore.getState().live;
      const started = inbox.running.filter(r => !runningIds.current.has(r.id));
      const stoppedRunning = [...runningIds.current].some(id => !inbox.running.some(r => r.id === id));
      runningIds.current = new Set(inbox.running.map(r => r.id));
      if (known.current === null) {
        known.current = new Set(inbox.unread.map(r => r.id));
        return;
      }
      const fresh = inbox.unread.filter(r => !known.current!.has(r.id));
      inbox.unread.forEach(r => known.current!.add(r.id));
      if (started.length || stoppedRunning || fresh.length) {
        if (!live) useChatStore.getState().fetchConversations();
        if (useTaskStore.getState().tasksLoaded) useTaskStore.getState().fetchTasks();
      }
      // A scheduled run started or finished in the conversation that is
      // loaded right now (a 延续同一对话 task, or 立即运行 from another tab):
      // the page holds a stale copy and is not following the run — reload
      // it, which also re-attaches to a live run. Skipped while this page is
      // already streaming/recovering a turn (it is following one).
      const chat = useChatStore.getState();
      const cur = chat.currentConversationId;
      const following = chat.isStreaming || chat.isRecovering;
      const onCur = (r: TaskRun) => !!cur && r.conversation_id === cur;
      if (following) inbox.running.filter(onCur).forEach(r => followed.current.add(r.id));
      const stale = started.some(onCur) || fresh.some(r => onCur(r) && !followed.current.has(r.id));
      if (cur && !following && stale && !live) {
        inbox.running.filter(onCur).forEach(r => followed.current.add(r.id));
        chat.switchConversation(cur, { force: true });
      }
      // Already looking at it — no need to announce it.
      announceRef.current(fresh
        .filter(r => !r.conversation_id || pathRef.current !== `/chat/${r.conversation_id}`)
        .map(runToast));
    };
    pollRef.current = poll;
    poll();
    const off = onLiveEvent(e => {
      if (e.type === 'inbox' || e.type === 'hello' || e.type === 'resync') poll();
    });
    return () => {
      stopped = true;
      off();
    };
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  // The fallback: poll while nothing is pushed to this tab.
  const live = useLiveStore(s => s.live);
  useEffect(() => {
    if (live) return;
    const t = setInterval(() => pollRef.current(), POLL_MS);
    const onVisible = () => { if (document.visibilityState === 'visible') pollRef.current(); };
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      clearInterval(t);
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, [live]);

  // Opening a run's conversation (from a toast, the sidebar, a task page)
  // counts as reading it.
  useEffect(() => {
    const m = location.pathname.match(/^\/chat\/([^/]+)$/);
    if (m && unread.some(r => r.conversation_id === m[1])) markRead({ conversation_id: m[1] });
    if (m) setToasts(ts => (ts.some(t => t.conversationId === m[1]) ? ts.filter(t => t.conversationId !== m[1]) : ts));
  }, [location.pathname, unread, markRead]);

  useEffect(() => {
    if (!toasts.length) return;
    const t = setTimeout(() => setToasts(ts => ts.slice(0, -1)), TOAST_MS);
    return () => clearTimeout(t);
  }, [toasts]);

  if (!toasts.length) return null;
  return createPortal(
    <div className="fixed z-[60] top-4 right-4 left-4 sm:left-auto sm:w-80 flex flex-col gap-2" aria-live="polite">
      {toasts.map(t => (
        <div key={t.key}
             className="animate-fade-in-up rounded-2xl border border-line bg-raised shadow-xl p-3.5">
          <div className="flex items-start gap-2.5">
            <RunStatusIcon status={t.status} className="w-4 h-4 mt-0.5 flex-shrink-0" />
            <div className="flex-1 min-w-0">
              <div className="text-[13px] font-semibold text-ink truncate">{t.headline}</div>
              {t.body && (
                <div className="mt-0.5 text-xs text-ink2 line-clamp-2 leading-relaxed">{t.body}</div>
              )}
              <button onClick={() => open(t)}
                      className="mt-2 text-xs font-semibold text-accent hover:underline">
                {t.status === 'succeeded' ? '查看结果' : '查看详情'}
              </button>
            </div>
            <button onClick={() => dismiss(t.key)} aria-label="关闭通知"
                    className="text-ink4 hover:text-ink2">
              <XIcon className="w-3.5 h-3.5" />
            </button>
          </div>
        </div>
      ))}
    </div>,
    document.body,
  );
}
