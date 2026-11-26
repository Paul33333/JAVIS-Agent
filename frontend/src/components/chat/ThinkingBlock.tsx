import { useState, useEffect, useRef, memo, useMemo, useCallback } from 'react';
import { SparklesIcon, ChevronRightIcon } from '../icons';
import { fmtDuration } from './ToolCallBlock';

/**
 * Above this, an expanded body is shown in a capped scroll area instead of
 * flowing with the conversation. Short chains keep the natural flow; only a
 * real wall of text (~70 lines at the 768px default width) would push the rest
 * of the turn and the answer several screens away.
 */
const LONG_CONTENT_CHARS = 4000;

interface ThinkingBlockProps {
  content: string;
  isPending: boolean;
  durationSec: number;
  /** Segment start (epoch s) — the live timer counts from here. */
  startTime: number;
}

function firstLine(text: string): string {
  return (text.split('\n').find(l => l.trim()) || '').trim();
}

/**
 * While streaming, the preview is the first line of the newest COMPLETED
 * paragraph: it advances once per paragraph instead of flickering per token,
 * and never shows a half-written line.
 */
function latestCompletedParagraphLine(text: string): string {
  const paragraphs = text.split(/\n[\t ]*\n/);
  // The last paragraph is still being written unless the text ends on a break.
  const done = /\n[\t ]*\n\s*$/.test(text) ? paragraphs : paragraphs.slice(0, -1);
  for (let i = done.length - 1; i >= 0; i--) {
    const line = firstLine(done[i]);
    if (line) return line;
  }
  return '';
}

/**
 * One line, collapsed until the reader opens it: 思考 · <what it's about>.
 * The old box showed only "思考过程 2.7s" — to learn what the model was
 * thinking about you had to open every one. Stays collapsed while streaming
 * too (the live preview line carries the progress).
 *
 * Open follows deepseek-harness's disclosure row: the preview leaves the
 * header (the body below says it in full — repeating its first line read as
 * a duplicate), the icon becomes the collapse chevron, and the body flows
 * with the conversation — the header sticks to the top instead, so the way
 * back is always in reach. Very long chains (LONG_CONTENT_CHARS+) open in a
 * capped scroll area instead, with an explicit 展开全文 that switches back to
 * the flowing mode: capping every block would turn reading into nested
 * scrolling, while never capping leaves a several-screen wall in the turn.
 */
function ThinkingBlock({ content, isPending, durationSec, startTime }: ThinkingBlockProps) {
  const [elapsed, setElapsed] = useState(0);
  const finalElapsedRef = useRef<number | null>(null);
  const [open, setOpen] = useState(false);
  // Latched when the row is opened: a block opened short and still streaming
  // must not suddenly shrink into the capped box mid-read. Re-latched on the
  // next open.
  const [capMode, setCapMode] = useState(false);
  // The reader opted into the full flow for a long body.
  const [full, setFull] = useState(false);

  // The capped body's bottom fade hides once the tail is visible — a permanent
  // gradient over already-read text would wrongly promise more content.
  const bodyRef = useRef<HTMLDivElement>(null);
  const [atEnd, setAtEnd] = useState(false);
  const checkAtEnd = useCallback(() => {
    const el = bodyRef.current;
    if (el) setAtEnd(el.scrollHeight - el.scrollTop - el.clientHeight < 8);
  }, []);

  useEffect(() => {
    if (!isPending) {
      if (elapsed > 0) finalElapsedRef.current = elapsed;
      return;
    }
    // Count from the segment's own start (server event time), not from mount
    // — a replay after re-attach mounts this mid-run.
    const tick = () => setElapsed(Math.max(0, Date.now() / 1000 - startTime));
    tick();
    const timer = setInterval(tick, 250);
    return () => clearInterval(timer);
  }, [isPending, startTime]); // eslint-disable-line react-hooks/exhaustive-deps

  const summary = useMemo(
    () => (isPending ? latestCompletedParagraphLine(content) : firstLine(content))
      .replace(/\*\*|__|`/g, '').replace(/^#{1,6}\s+/, ''),
    [content, isPending],
  );

  const capped = open && capMode && !full;

  const toggleOpen = () => {
    // Latch the mode afresh on every open: a previous 展开全文 must not stick.
    if (!open) {
      setCapMode(content.length > LONG_CONTENT_CHARS);
      setFull(false);
    }
    setOpen(o => !o);
  };

  // Content grows while streaming: re-measure so the fade reflects the tail.
  useEffect(() => {
    if (capped) checkAtEnd();
  }, [capped, content, checkAtEnd]);

  if (!content.trim()) return null;

  const displayDuration = isPending ? elapsed
    : (finalElapsedRef.current ?? durationSec);

  return (
    <div className="mb-0.5">
      <button
        type="button"
        onClick={toggleOpen}
        aria-expanded={open}
        // Opaque while open: the header is sticky over its own body. 
        className={`group/think w-full flex items-center gap-2 h-7 px-1.5 rounded-md text-left text-[13px] text-ink3 hover:text-ink2 transition-colors ${
          open ? 'sticky top-0 z-[1] bg-page' : 'hover:bg-wash'
        }`}
      >
        {/* Collapsed: the thinking glyph, swapped for a ⌄ on hover; open: ⌃. */}
        <span className="relative w-3.5 h-3.5 flex-shrink-0">
          {open ? (
            <ChevronRightIcon className="w-3.5 h-3.5 -rotate-90" />
          ) : (
            <>
              <SparklesIcon className={`absolute inset-0 w-3.5 h-3.5 transition-opacity group-hover/think:opacity-0 ${isPending ? 'text-accent' : ''}`} />
              <ChevronRightIcon className="absolute inset-0 w-3.5 h-3.5 rotate-90 opacity-0 transition-opacity group-hover/think:opacity-100" />
            </>
          )}
        </span>
        <span className={`flex-shrink-0 ${isPending ? 'live-text' : ''}`}>{isPending && !summary ? '思考中…' : '思考'}</span>
        {!open && summary && (
          <>
            <span className="flex-shrink-0 w-0.5 h-0.5 rounded-full bg-current opacity-60" aria-hidden />
            <span
              className="flex-1 min-w-0 truncate"
              style={isPending ? { maskImage: 'linear-gradient(to right, black calc(100% - 48px), transparent)' } : undefined}
            >
              {summary}
            </span>
          </>
        )}
        <span className="ml-auto flex-shrink-0 pl-2 pr-[22px] num text-xs text-ink4">
          {displayDuration > 0 ? fmtDuration(displayDuration) : isPending ? '…' : ''}
        </span>
      </button>

      {/* Indented to the title text: px-1.5 + 14px glyph + gap-2 = 28px. */}
      {open && (
        <div className="pl-7 pr-2 pt-0.5 pb-2 text-xs leading-relaxed whitespace-pre-wrap break-words text-ink2">
          {capped ? (
            <>
              <div className="relative">
                <div
                  ref={bodyRef}
                  onScroll={checkAtEnd}
                  className="max-h-[min(60vh,560px)] overflow-y-auto scrollbar-thin"
                >
                  {content}
                </div>
                {!atEnd && (
                  <div className="pointer-events-none absolute bottom-0 left-0 right-0 h-10 bg-gradient-to-t from-page to-transparent" />
                )}
              </div>
              <button
                type="button"
                onClick={() => setFull(true)}
                className="mt-1 text-xs text-ink3 hover:text-ink underline decoration-line2 underline-offset-2 transition-colors"
              >
                展开全文（共 {content.length.toLocaleString()} 字）
              </button>
            </>
          ) : (
            <>
              <div>{content}</div>
              {content.length > LONG_CONTENT_CHARS && (
                <button
                  type="button"
                  onClick={() => { setCapMode(true); setFull(false); }}
                  className="mt-1 text-xs text-ink3 hover:text-ink underline decoration-line2 underline-offset-2 transition-colors"
                >
                  收起长内容
                </button>
              )}
            </>
          )}
        </div>
      )}
    </div>
  );
}

export default memo(ThinkingBlock);
