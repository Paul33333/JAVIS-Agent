import { Fragment, useEffect, useLayoutEffect, useRef } from 'react';
import { useChatStore } from '../../store/chatStore';
import { useAutoScroll } from '../../hooks/useAutoScroll';
import MessageBubble from './MessageBubble';
import PendingIndicator from './PendingIndicator';
import { dayKey, dayLabel } from '../../utils/turns';
import type { Message } from '../../types';
import { ArrowDownIcon } from '../icons';

/** The day a question opens, once the conversation spans several; null
    otherwise. `before`: the time of the last question before the loaded ones. */
function startsDay(messages: Message[], i: number, before: number | undefined): string | null {
  const m = messages[i];
  if (m.role !== 'user' || m.createdAt == null) return null;
  const key = dayKey(m.createdAt);
  for (let j = i - 1; j >= 0; j--) {
    const p = messages[j];
    if (p.role === 'user' && p.createdAt != null) return dayKey(p.createdAt) === key ? null : key;
  }
  if (before != null) return dayKey(before) === key ? null : key;
  // The first question: named only when it is not today's.
  return key === dayKey(Date.now()) ? null : key;
}

/** Closer than this to the top, the turns before the loaded ones are fetched. */
const LOAD_OLDER_PX = 800;

export default function ChatView() {
  const messages = useChatStore(s => s.messages);
  const isStreaming = useChatStore(s => s.isStreaming);
  const currentConversationId = useChatStore(s => s.currentConversationId);
  const { ref, containerRef, isFollowing, jumpToBottom, followLatest } = useAutoScroll(messages, currentConversationId);
  const olderCount = useChatStore(s => s.olderTurns.length);
  const lastOlderAt = useChatStore(s => s.olderTurns[s.olderTurns.length - 1]?.createdAt);
  const loadingOlder = useChatStore(s => s.loadingOlder);

  // Earlier turns arrive above what is on screen: the view stays on what the
  // reader was reading. Measured on the message that was first (unless the
  // browser's own scroll anchoring already kept it in place, the delta is
  // what was added above it).
  const anchor = useRef<{ id: string; top: number } | null>(null);
  const firstId = messages[0]?.id;
  const captureAnchor = () => {
    const el = containerRef.current;
    const first = useChatStore.getState().messages[0];
    const node = first && document.getElementById(`turn-${first.id}`);
    anchor.current = el && node ? { id: first.id, top: node.getBoundingClientRect().top } : null;
  };
  useLayoutEffect(() => {
    const a = anchor.current;
    const el = containerRef.current;
    if (!a || !el || a.id === firstId) return;
    anchor.current = null;
    const node = document.getElementById(`turn-${a.id}`);
    if (node) el.scrollTop += node.getBoundingClientRect().top - a.top;
  }, [firstId, containerRef]);

  // Scrolled near the top: one step back. A page too short to scroll steps
  // back by itself (not on a mere scrollTop of 0: a page just loaded is
  // there until it snaps to the bottom).
  useEffect(() => {
    const el = containerRef.current;
    if (!el || !olderCount) return;
    const load = () => {
      const st = useChatStore.getState();
      if (st.loadingOlder || !st.olderTurns.length) return;
      captureAnchor();
      void st.loadOlder();
    };
    const check = () => { if (el.scrollTop <= LOAD_OLDER_PX) load(); };
    if (el.scrollHeight <= el.clientHeight) load();
    el.addEventListener('scroll', check, { passive: true });
    return () => el.removeEventListener('scroll', check);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [containerRef, olderCount, firstId]);
  // Sending a question (or a mid-run message) brings the view to it. Any
  // scroll up stops following (so a reader is never yanked down by streamed
  // tokens), and only reaching the bottom resumed it: a question sent after
  // scrolling up even one notch ran its whole turn off-screen (2026-11-12).
  const followLatestTick = useChatStore(s => s.followLatestTick);
  useEffect(() => {
    if (followLatestTick > 0) followLatest();
  }, [followLatestTick, followLatest]);

  // The bottom indicator only bridges the gap before the first token arrives.
  // Once segments exist, the message itself shows progress (thinking block,
  // tool spinners, PendingIndicator) — a second marker + dots is just noise.
  const lastMessage = messages[messages.length - 1];
  const showStreamingIndicator = isStreaming
    && (!lastMessage || lastMessage.role !== 'assistant' || lastMessage.segments.every(s => s.type === 'plan'));

  // ── Virtual keyboard handling for mobile ──────────────────────
  useEffect(() => {
    const viewport = window.visualViewport;
    if (!viewport) return;

    let prevHeight = viewport.height;
    const handler = () => {
      const currentHeight = viewport.height;
      // Keyboard opened: viewport shrinks
      if (prevHeight - currentHeight > 80) {
        // Scroll to bottom so input stays visible
        const el = containerRef.current;
        if (el) {
          requestAnimationFrame(() => {
            el.scrollTop = el.scrollHeight;
          });
        }
      }
      prevHeight = currentHeight;
    };

    viewport.addEventListener('resize', handler);
    return () => viewport.removeEventListener('resize', handler);
  }, []);

  return (
    <div
      ref={ref}
      className="chat-scroll flex-1 overflow-y-auto overflow-x-hidden px-1 pt-2 pb-10"
    >
      {/* ── Messages ──────────────────────────────────────────── */}
      {/* Empty conversations never reach here — ChatPage renders WelcomeHero
          (centered composer + example tasks) instead of ChatView. */}
      {olderCount > 0 && (
        <div className="flex justify-center pt-1 pb-3">
          {loadingOlder
            ? <PendingIndicator label="正在载入更早的对话" />
            : (
              <button type="button" onClick={() => { captureAnchor(); void useChatStore.getState().loadOlder(); }}
                      className="h-7 px-2 text-[13px] text-ink3 hover:text-ink transition-colors">
                更早的 {olderCount} 轮
              </button>
            )}
        </div>
      )}
      {messages.map((msg, i) => {
        const day = startsDay(messages, i, lastOlderAt);
        return (
          <Fragment key={msg.id}>
            {day && (
              <div className="flex items-center gap-3 pt-8 first:pt-1 text-xs text-ink3 select-none" data-day={day}>
                <span className="font-medium text-ink2">{dayLabel(day)}</span>
                <span className="flex-1 h-px bg-line" />
              </div>
            )}
            <MessageBubble message={msg} msgIndex={i} isLast={i === messages.length - 1} />
          </Fragment>
        );
      })}

      {/* Streaming indicator — only before the first token arrives */}
      {showStreamingIndicator && <div className="mt-3"><PendingIndicator label="正在处理" /></div>}

      {/* Back to the bottom, once the user has scrolled away from it. Sticky
          inside the scroll container (zero height, so it adds no layout): a
          fixed button would need --composer-inset, and a wrapper around this
          container would change what TurnOutline measures the column by. */}
      {!isFollowing && (
        <div className="sticky bottom-4 z-10 h-0 flex items-end justify-center pointer-events-none">
          <button
            type="button"
            onClick={jumpToBottom}
            aria-label="回到底部"
            className="pointer-events-auto w-9 h-9 flex items-center justify-center rounded-full pop text-ink2 hover:text-ink transition-colors animate-fade-in"
          >
            <ArrowDownIcon className="w-4 h-4" />
          </button>
        </div>
      )}
    </div>
  );
}
