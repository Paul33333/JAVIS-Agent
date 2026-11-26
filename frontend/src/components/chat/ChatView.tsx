import { Fragment, useEffect } from 'react';
import { useChatStore } from '../../store/chatStore';
import { useAutoScroll } from '../../hooks/useAutoScroll';
import MessageBubble from './MessageBubble';
import PendingIndicator from './PendingIndicator';
import { dayKey, dayLabel } from '../../utils/turns';
import type { Message } from '../../types';
import { ArrowDownIcon } from '../icons';

/** The day a question opens, once the conversation spans several; null otherwise. */
function startsDay(messages: Message[], i: number): string | null {
  const m = messages[i];
  if (m.role !== 'user' || m.createdAt == null) return null;
  const key = dayKey(m.createdAt);
  for (let j = i - 1; j >= 0; j--) {
    const p = messages[j];
    if (p.role === 'user' && p.createdAt != null) return dayKey(p.createdAt) === key ? null : key;
  }
  // The first question: named only when it is not today's.
  return key === dayKey(Date.now()) ? null : key;
}

export default function ChatView() {
  const messages = useChatStore(s => s.messages);
  const isStreaming = useChatStore(s => s.isStreaming);
  const currentConversationId = useChatStore(s => s.currentConversationId);
  const { ref, containerRef, isFollowing, jumpToBottom, followLatest } = useAutoScroll(messages, currentConversationId);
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
      {messages.map((msg, i) => {
        const day = startsDay(messages, i);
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
