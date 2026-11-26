import { useCallback, useLayoutEffect, useRef, useState } from 'react';

/**
 * Drag handles on both sides of the conversation column, ported from
 * deepseek-harness's ConversationWidthControls: the column stays centered, so
 * dragging one edge outward by dx widens the content by 2·dx.
 *
 * The width is published as `--chat-content-width` on the chat column, and the
 * top bar + message column + composer all consume the same variable — widening
 * only the messages would leave the composer at its old width. The preference
 * is persisted in localStorage and clamped to the LIVE column width (the
 * sidebar and the right-side panels change it), but a clamped display
 * value is never written back: closing a panel restores the user's width.
 */

/** localStorage key for the dragged content-column width (px). */
const STORAGE_KEY = 'dra-chat-content-width';
/**
 * The default is adaptive rather than one fixed number: 768 (the old
 * `max-w-3xl`, a comfortable reading measure) on laptop-sized columns, growing
 * with the column up to 820 on large monitors. A fixed larger default would
 * make the column effectively full-width on a 1366px laptop, where long lines
 * hurt reading; a fixed 768 leaves a third of a 27" screen unused.
 */
const DEFAULT_WIDTH = 768;
const DEFAULT_WIDTH_MAX = 820;
const DEFAULT_WIDTH_RATIO = 0.72;
const MIN_WIDTH = 640;
/** Horizontal room kept outside the content column for both handles. */
const EDGE_BUDGET = 96;
/** Strip geometry: 24px clear of the content edge, 10px of grab area. */
const HANDLE_GAP = 24;
const HANDLE_WIDTH = 10;

type Side = 'left' | 'right';

function readPref(): number | null {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (raw === null) return null;
    const value = Number(raw);
    return Number.isFinite(value) && value > 0 ? value : null;
  } catch {
    return null;
  }
}

/** Clamp a desired width to the handles' minimum and the current column. */
function clampWidth(value: number, column: number): number {
  return Math.min(Math.max(value, MIN_WIDTH), Math.max(MIN_WIDTH, column - EDGE_BUDGET));
}

/** Width used until the user drags (or after a double-click reset). */
function adaptiveDefault(column: number): number {
  return Math.min(DEFAULT_WIDTH_MAX, Math.max(DEFAULT_WIDTH, Math.round(column * DEFAULT_WIDTH_RATIO)));
}

interface ChatWidthHandlesProps {
  /**
   * The chat column (position: relative) that owns the width variable. Passed
   * as the element, not a ref object: this component is the column's child, so
   * its layout effect runs before the parent's ref is attached. With a ref the
   * first run saw null and never re-ran — production builds then showed no
   * handles at all (dev hid it: StrictMode re-runs effects).
   */
  container: HTMLDivElement | null;
}

export default function ChatWidthHandles({ container }: ChatWidthHandlesProps) {
  const prefRef = useRef<number | null>(readPref());
  const displayRef = useRef(DEFAULT_WIDTH);
  const columnRef = useRef(0);
  const [display, setDisplay] = useState(DEFAULT_WIDTH);
  const [column, setColumn] = useState(0);
  const [dragging, setDragging] = useState<Side | null>(null);
  const drag = useRef<{ side: Side; originX: number; base: number; moved: boolean } | null>(null);

  const publish = useCallback((col: number, pref: number | null) => {
    const el = container;
    if (!el) return;
    const width = clampWidth(pref ?? adaptiveDefault(col), col);
    displayRef.current = width;
    setDisplay(width);
    el.style.setProperty('--chat-content-width', `${width}px`);
  }, [container]);

  // Re-publish on every column resize (sidebar collapse, right-side panels,
  // window) so the displayed width never overflows.
  useLayoutEffect(() => {
    const el = container;
    if (!el) return;
    const update = () => {
      const col = el.clientWidth;
      columnRef.current = col;
      setColumn(col);
      publish(col, prefRef.current);
    };
    update();
    const observer = new ResizeObserver(update);
    observer.observe(el);
    window.addEventListener('resize', update);
    return () => {
      observer.disconnect();
      window.removeEventListener('resize', update);
      el.style.removeProperty('--chat-content-width');
    };
  }, [container, publish]);

  const onPointerDown = (side: Side) => (e: React.PointerEvent<HTMLDivElement>) => {
    if (e.button !== 0) return;
    e.preventDefault();
    e.currentTarget.setPointerCapture(e.pointerId);
    drag.current = { side, originX: e.clientX, base: displayRef.current, moved: false };
    setDragging(side);
  };

  const onPointerMove = (e: React.PointerEvent<HTMLDivElement>) => {
    const d = drag.current;
    if (!d) return;
    const dx = e.clientX - d.originX;
    if (dx !== 0) d.moved = true;
    const outward = d.side === 'right' ? dx : -dx;
    const width = clampWidth(d.base + outward * 2, columnRef.current);
    prefRef.current = width;
    publish(columnRef.current, width);
  };

  const finishDrag = (e: React.PointerEvent<HTMLDivElement>, persist: boolean) => {
    const d = drag.current;
    if (!d) return;
    drag.current = null;
    if (e.currentTarget.hasPointerCapture(e.pointerId)) {
      e.currentTarget.releasePointerCapture(e.pointerId);
    }
    setDragging(null);
    if (!persist) {
      // Cancelled: abandon the in-progress width and restore the saved one.
      prefRef.current = readPref();
      publish(columnRef.current, prefRef.current);
    } else if (d.moved) {
      try {
        localStorage.setItem(STORAGE_KEY, String(Math.round(displayRef.current)));
      } catch { /* storage unavailable — the session still uses the width */ }
    }
  };

  const resetWidth = () => {
    try {
      localStorage.removeItem(STORAGE_KEY);
    } catch { /* ignore */ }
    prefRef.current = null;
    publish(columnRef.current, null);
  };

  // The strips sit outside the centered column, so the wheel would otherwise
  // do nothing over them (the app shell itself doesn't scroll). Forward it to
  // the transcript, like dsh's handles.
  const onWheel = (e: React.WheelEvent<HTMLDivElement>) => {
    const scrollport = container?.querySelector<HTMLElement>('.chat-scroll');
    if (!scrollport || e.ctrlKey || e.deltaY === 0) return;
    let dy = e.deltaY;
    if (e.deltaMode === 1) {
      const lineHeight = Number.parseFloat(getComputedStyle(scrollport).lineHeight);
      dy *= Number.isFinite(lineHeight) ? lineHeight : 16;
    } else if (e.deltaMode === 2) {
      dy *= scrollport.clientHeight;
    }
    scrollport.scrollBy({ top: dy });
  };

  const effective = Math.min(display, column);
  const slack = column - effective;
  // No room for both handles (narrow window, an open preview panel): leave the content full-width and hide them.
  if (column === 0 || slack < 2 * (HANDLE_GAP + HANDLE_WIDTH) + 8) return null;

  const renderHandle = (side: Side) => {
    const left = side === 'left'
      ? `calc(50% - ${effective / 2 + HANDLE_GAP + HANDLE_WIDTH}px)`
      : `calc(50% + ${effective / 2 + HANDLE_GAP}px)`;
    return (
      <div
        key={side}
        role="separator"
        aria-orientation="vertical"
        aria-label="拖动调整内容宽度，双击恢复默认"
        title="拖动调整内容宽度，双击恢复默认"
        onPointerDown={onPointerDown(side)}
        onPointerMove={onPointerMove}
        onPointerUp={(e) => finishDrag(e, true)}
        onPointerCancel={(e) => finishDrag(e, false)}
        onLostPointerCapture={(e) => finishDrag(e, false)}
        onWheel={onWheel}
        onDoubleClick={resetWidth}
        className="hidden lg:block group/width absolute top-0 bottom-0 z-10 touch-none cursor-col-resize"
        style={{ left, width: HANDLE_WIDTH }}
      >
        <span className={`pointer-events-none absolute inset-y-0 left-1/2 w-px -translate-x-1/2 transition-colors ${
          dragging === side
            ? 'bg-accent'
            : 'bg-transparent group-hover/width:bg-line2'
        }`} />
      </div>
    );
  };

  return <>{renderHandle('left')}{renderHandle('right')}</>;
}
