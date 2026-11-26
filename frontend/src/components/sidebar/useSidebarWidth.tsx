import { useCallback, useEffect, useRef, useState } from 'react';

/**
 * Drag-to-resize for the expanded desktop sidebar (right-edge grab strip),
 * the same gesture as the chat column and the right-side panels.
 *
 * The preference is persisted in localStorage and clamped to the LIVE window
 * (the chat keeps at least CHAT_MIN_PX), but a clamped display value is never
 * written back — widening the window restores the user's width, like
 * ChatWidthHandles. Double-click resets.
 */

const WIDTH_KEY = 'dra-sidebar-width';
export const SIDEBAR_DEFAULT_WIDTH = 260;
const MIN_WIDTH = 220;
const MAX_WIDTH = 420;
/** Room always left for the chat column next to the sidebar. */
const CHAT_MIN_PX = 560;

function readPref(): number | null {
  try {
    const n = Number(localStorage.getItem(WIDTH_KEY));
    return Number.isFinite(n) && n > 0 ? n : null;
  } catch {
    return null;
  }
}

function clampWidth(w: number): number {
  const room = typeof window !== 'undefined' ? window.innerWidth - CHAT_MIN_PX - 68 : MAX_WIDTH;
  return Math.round(Math.max(MIN_WIDTH, Math.min(MAX_WIDTH, room, w)));
}

export function useSidebarWidth() {
  const prefRef = useRef<number>(readPref() ?? SIDEBAR_DEFAULT_WIDTH);
  const [width, setWidth] = useState(() => clampWidth(prefRef.current));
  const [dragging, setDragging] = useState(false);
  const drag = useRef<{ originX: number; base: number; moved: boolean } | null>(null);

  useEffect(() => {
    const onResize = () => setWidth(clampWidth(prefRef.current));
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, []);

  // A drag in progress must not select text or flicker the cursor as the
  // pointer outruns the 6px strip.
  useEffect(() => {
    if (!dragging) return;
    document.body.style.userSelect = 'none';
    document.body.style.cursor = 'col-resize';
    return () => { document.body.style.userSelect = ''; document.body.style.cursor = ''; };
  }, [dragging]);

  const onPointerDown = useCallback((e: React.PointerEvent<HTMLDivElement>) => {
    if (e.button !== 0) return;
    e.preventDefault();
    e.currentTarget.setPointerCapture(e.pointerId);
    drag.current = { originX: e.clientX, base: width, moved: false };
    setDragging(true);
  }, [width]);

  const onPointerMove = useCallback((e: React.PointerEvent<HTMLDivElement>) => {
    const d = drag.current;
    if (!d) return;
    const dx = e.clientX - d.originX;
    if (dx !== 0) d.moved = true;
    const w = clampWidth(d.base + dx);
    prefRef.current = w;
    setWidth(w);
  }, []);

  const finish = useCallback((e: React.PointerEvent<HTMLDivElement>, persist: boolean) => {
    const d = drag.current;
    if (!d) return;
    drag.current = null;
    if (e.currentTarget.hasPointerCapture(e.pointerId)) e.currentTarget.releasePointerCapture(e.pointerId);
    setDragging(false);
    if (!persist) {
      prefRef.current = readPref() ?? SIDEBAR_DEFAULT_WIDTH;
      setWidth(clampWidth(prefRef.current));
    } else if (d.moved) {
      try { localStorage.setItem(WIDTH_KEY, String(prefRef.current)); } catch { /* session-only */ }
    }
  }, []);

  const reset = useCallback(() => {
    try { localStorage.removeItem(WIDTH_KEY); } catch { /* ignore */ }
    prefRef.current = SIDEBAR_DEFAULT_WIDTH;
    setWidth(clampWidth(SIDEBAR_DEFAULT_WIDTH));
  }, []);

  return {
    width,
    dragging,
    handleProps: {
      onPointerDown,
      onPointerMove,
      onPointerUp: (e: React.PointerEvent<HTMLDivElement>) => finish(e, true),
      onPointerCancel: (e: React.PointerEvent<HTMLDivElement>) => finish(e, false),
      onLostPointerCapture: (e: React.PointerEvent<HTMLDivElement>) => finish(e, false),
      onDoubleClick: reset,
    },
  };
}

type HandleProps = ReturnType<typeof useSidebarWidth>['handleProps'];

/** The grab strip on the sidebar's right edge (the sidebar is `relative`). */
export function SidebarResizeHandle({ dragging, ...props }: HandleProps & { dragging: boolean }) {
  return (
    <div
      role="separator"
      aria-orientation="vertical"
      aria-label="拖动调整列表宽度，双击恢复默认"
      title="拖动调整列表宽度，双击恢复默认"
      {...props}
      className="group/sbw absolute top-0 bottom-0 -right-[4px] w-[8px] z-20 cursor-col-resize touch-none"
    >
      <span className={`pointer-events-none absolute inset-y-0 left-1/2 -translate-x-1/2 w-[2px] transition-colors ${
        dragging ? 'bg-accent' : 'bg-transparent group-hover/sbw:bg-accent/70'
      }`} />
    </div>
  );
}
