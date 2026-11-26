/**
 * Javis notices (dra-notify). Mounted once in the app shell, like TaskNotifier:
 *
 * - reads the unread notices when the live stream says they changed (a `javis`
 *   event), on (re)connect, and every POLL_MS while it is not connected;
 * - the first read only seeds what is already known: notices that arrived
 *   while no page was open are announced by the badge on the Javis entry,
 *   not by a burst of toasts;
 * - a new notice is a toast, with its attachments (`dra-notify --file`) as
 *   chips that open the file. Everything outside the page is Web Push
 *   (javis.md §P3.23): with the browser's permission this browser is
 *   subscribed on every load (`syncPush`), and the service worker shows the
 *   notice whenever no Javis window has the focus — tabs closed too — and
 *   routes its click here (`onPushOpen`). The toast offers the permission.
 *   Without push in this browser a background tab raises the browser's
 *   notification itself. The backend's own notification (macOS osascript)
 *   is only the fallback for an owner with no subscribed browser;
 * - every notice can be rated (有用 / 不必打扰 + a note, javis.md §P3.24):
 *   in the toast, and after a click on a system notification, which lands
 *   with `?notice=ID` (or the service worker's message) and keeps that notice
 *   pinned — not timed out, not cleared by opening the main line — until closed;
 * - opening the main line marks every notice read;
 * - it keeps the task list and the status summary fresh (`useJavisLive`):
 *   the sidebar lists the tasks under Javis on every page.
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useLocation, useNavigate } from 'react-router-dom';
import { onLiveEvent, useLiveStore } from '../../store/liveEvents';
import { useJavisStore, type JavisNotice } from '../../store/javisStore';
import JavisMark, { faviconSvg, useJavisReady, useJavisState } from './JavisMark';
import { useJavisLive } from './JavisTasks';
import { XIcon } from '../icons';
import JavisFileChips from './JavisFiles';
import { onPushOpen } from '../../utils/webPush';
import JavisNoticeRating from './JavisNoticeRating';

const POLL_MS = 30_000;
const TOAST_MS = 20_000;

export default function JavisNotifier() {
  const navigate = useNavigate();
  const location = useLocation();
  const mainlineId = useJavisStore(s => s.mainlineId);
  const unread = useJavisStore(s => s.unread);
  const [toasts, setToasts] = useState<JavisNotice[]>([]);
  const [pinned, setPinned] = useState<JavisNotice | null>(null);
  const push = useJavisStore(s => s.push);
  // The tab icon is Javis's state (JavisMark, javis.md §P3.16, §P3.32): amber
  // when something waits on the owner, a green dot when a result waits unopened. The summary behind
  // the "working" state is re-read on every `javis` event, on any page.
  const javisState = useJavisState();
  const ready = useJavisReady() > 0;
  useJavisLive();
  useEffect(() => {
    if (!javisState) return;
    const link = document.querySelector<HTMLLinkElement>('link[rel="icon"]');
    if (link) link.href = faviconSvg(javisState, ready);
  }, [javisState, ready]);
  useEffect(() => {
    if (!mainlineId) return;
    useJavisStore.getState().fetchStatus();
    return onLiveEvent(e => {
      if (e.type === 'javis' || e.type === 'run' || e.type === 'hello' || e.type === 'resync') {
        useJavisStore.getState().fetchStatus();
      }
    });
  }, [mainlineId]);
  const known = useRef<Set<number> | null>(null);
  const pathRef = useRef(location.pathname);
  pathRef.current = location.pathname;

  const onMainline = useCallback(() => {
    const id = useJavisStore.getState().mainlineId;
    return !!id && document.visibilityState === 'visible' && pathRef.current === `/chat/${id}`;
  }, []);

  const openMainline = useCallback(() => {
    const id = useJavisStore.getState().mainlineId;
    setToasts([]);
    if (id) navigate(`/chat/${id}`);
  }, [navigate]);

  // A notice from a task that waits for the owner (scan a QR code, answer a
  // question) leads to that task, not the main line (javis.md §P3.21).
  const taskOf = useCallback((n: JavisNotice) => {
    const id = useJavisStore.getState().mainlineId;
    return n.conversation_id && n.conversation_id !== id ? n.conversation_id : null;
  }, []);
  const openNotice = useCallback((n: JavisNotice) => {
    const task = taskOf(n);
    if (!task) { openMainline(); return; }
    setToasts(ts => ts.filter(t => t.id !== n.id));
    useJavisStore.getState().markRead([n.id]);
    navigate(`/chat/${task}`);
  }, [taskOf, openMainline, navigate]);

  const poll = useCallback(async () => {
    const list = await useJavisStore.getState().fetchUnread();
    if (!list) return;
    if (known.current === null) {
      known.current = new Set(list.map(n => n.id));
      return;
    }
    const fresh = list.filter(n => !known.current!.has(n.id));
    list.forEach(n => known.current!.add(n.id));
    if (!fresh.length) return;
    if (onMainline()) {
      // Already looking at the main line: the answer is right there.
      useJavisStore.getState().markRead(fresh.map(n => n.id));
      return;
    }
    setToasts(ts => [...fresh.slice().reverse(), ...ts].slice(0, 3));
    // The system notification is the service worker's when this browser is
    // subscribed (Web Push, javis.md §P3.23). Without push here (JAVIS_PUSH=0,
    // an http LAN address, a failed subscribe) a background tab raises its
    // own, as before push existed.
    if (useJavisStore.getState().push !== 'on' && document.visibilityState !== 'visible'
        && 'Notification' in window && Notification.permission === 'granted') {
      for (const n of fresh) {
        try {
          const sys = new Notification('Javis', { body: n.text.slice(0, 180), tag: `javis-${n.id}` });
          sys.onclick = () => { window.focus(); openNotice(n); sys.close(); };
        } catch { /* some browsers only allow notifications from a service worker */ }
      }
    }
  }, [onMainline, openNotice]);

  // A click on a system notification: the service worker routes an open
  // window here, or opens a new one at `?notice=ID`. Either way the notice
  // stays pinned so it can be rated.
  const pin = useCallback(async (id: number) => {
    const n = await useJavisStore.getState().fetchNotice(id);
    if (n) setPinned(n);
  }, []);
  useEffect(() => onPushOpen((path, id) => {
    setToasts([]);
    navigate(path);
    if (id != null) pin(id);
  }), [navigate, pin]);
  useEffect(() => {
    const params = new URLSearchParams(location.search);
    const id = Number(params.get('notice'));
    if (!mainlineId || !params.has('notice')) return;
    params.delete('notice');
    const rest = params.toString();
    navigate(`${location.pathname}${rest ? `?${rest}` : ''}`, { replace: true });
    if (Number.isInteger(id) && id > 0) pin(id);
  }, [location.search, location.pathname, mainlineId, navigate, pin]);

  // Find the main line once (owner only), then start listening.
  useEffect(() => {
    let off: (() => void) | undefined;
    let alive = true;
    useJavisStore.getState().init().then(id => {
      if (!id || !alive) return;
      useJavisStore.getState().syncPush();
      poll();
      off = onLiveEvent(e => {
        if (e.type === 'javis' || e.type === 'hello' || e.type === 'resync') poll();
      });
    });
    return () => { alive = false; off?.(); };
  }, [poll]);

  // The fallback: poll while nothing is pushed to this tab.
  const live = useLiveStore(s => s.live);
  useEffect(() => {
    if (live || !mainlineId) return;
    const t = setInterval(poll, POLL_MS);
    const onVisible = () => { if (document.visibilityState === 'visible') poll(); };
    document.addEventListener('visibilitychange', onVisible);
    return () => { clearInterval(t); document.removeEventListener('visibilitychange', onVisible); };
  }, [live, mainlineId, poll]);

  // Opening the main line reads everything.
  useEffect(() => {
    if (!mainlineId || location.pathname !== `/chat/${mainlineId}`) return;
    setToasts([]);
    if (unread.length) useJavisStore.getState().markRead();
  }, [location.pathname, mainlineId, unread.length]);

  // Opening a task reads the notices that point at it.
  useEffect(() => {
    const ids = unread.filter(n => n.conversation_id && n.conversation_id !== mainlineId
                                   && location.pathname === `/chat/${n.conversation_id}`).map(n => n.id);
    if (!ids.length) return;
    setToasts(ts => ts.filter(t => !ids.includes(t.id)));
    useJavisStore.getState().markRead(ids);
  }, [location.pathname, mainlineId, unread]);

  useEffect(() => {
    if (!toasts.length) return;
    const t = setTimeout(() => setToasts(ts => ts.slice(0, -1)), TOAST_MS);
    return () => clearTimeout(t);
  }, [toasts]);

  if (!toasts.length && !pinned) return null;
  const shown = pinned ? [pinned, ...toasts.filter(t => t.id !== pinned.id)] : toasts;
  const close = (n: JavisNotice) => {
    if (pinned?.id === n.id) setPinned(null);
    setToasts(ts => ts.filter(t => t.id !== n.id));
  };
  return createPortal(
    <div className="fixed z-[60] bottom-24 right-4 left-4 sm:left-auto sm:w-[340px] flex flex-col gap-2" aria-live="polite">
      {shown.map(n => (
        <div key={n.id} data-testid={pinned?.id === n.id ? 'javis-notice-pinned' : 'javis-notice-toast'}
             className="animate-fade-in-up pop rounded-2xl shadow-xl p-4">
          <div className="flex items-start gap-2.5">
            <JavisMark size={20} className="mt-0.5" />
            <div className="flex-1 min-w-0">
              <div className="text-sm text-ink line-clamp-5 leading-relaxed whitespace-pre-line">{n.text}</div>
              {!!n.files?.length && (
                <JavisFileChips className="mt-2" files={n.files} onOpen={() => close(n)} />
              )}
              <div className="mt-2">
                {/* Once rated it stays (pinned): the note field must not time out under the cursor. */}
                <JavisNoticeRating notice={n} compact
                                   onRated={r => { setPinned({ ...n, ...r }); setToasts(ts => ts.filter(t => t.id !== n.id)); }} />
              </div>
              <div className="mt-2 flex items-center gap-3">
                {pinned?.id !== n.id && (
                  <button onClick={() => openNotice(n)}
                          className="text-xs font-medium text-ink underline decoration-line2 underline-offset-[3px]">
                    {taskOf(n) ? '打开任务' : '打开主线'}
                  </button>
                )}
                {push === 'off' && (
                  <button onClick={() => useJavisStore.getState().enablePush()}
                          title="不在 Javis 页面、甚至关掉标签页时，也用系统通知提醒你"
                          className="text-xs text-ink3 hover:text-ink2 hover:underline">
                    开启桌面通知
                  </button>
                )}
              </div>
            </div>
            <button onClick={() => close(n)} aria-label="关闭通知"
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
