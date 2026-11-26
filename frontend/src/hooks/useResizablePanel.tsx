/**
 * Drag-to-resize behaviour shared by the right-side panels (FilePreview,
 * ToolDetailPanel, WorkspacePanel) — before this they were three fixed widths
 * and one draggable one, so the grab strip users learned on the file preview
 * silently did nothing on the other two.
 *
 * The width is clamped to the panel's own [min, max] *and* to whatever the
 * window leaves after the sidebar + chat column (re-clamped on `resize`, which
 * Sidebar also dispatches when its own width settles), and is persisted per panel so
 * it survives reloads. Inline width applies on desktop split-screen only —
 * below lg: the panels are full-screen overlays.
 */
import { useState, useEffect, useCallback, useRef } from 'react';

/** Space kept free for the chat column at any panel width, on top of the
    sidebar (whose live width Sidebar publishes as --sidebar-width — it is
    user-resizable, so a fixed guess would let a wide sidebar squeeze the chat). */
const CHAT_RESERVED_PX = 60;
const SIDEBAR_FALLBACK_PX = 260;

function reservedPx(): number {
  const raw = getComputedStyle(document.documentElement).getPropertyValue('--sidebar-width');
  const sidebar = Number.parseFloat(raw);
  return (Number.isFinite(sidebar) ? sidebar : SIDEBAR_FALLBACK_PX) + CHAT_RESERVED_PX;
}

/** Below this the panels are full-screen overlays, not a split-screen column. */
const DESKTOP_MIN_PX = 1024;

interface Options {
  /** localStorage key — one per panel, so widths are remembered independently. */
  storageKey: string;
  defaultWidth: number;
  minWidth: number;
  maxWidth: number;
}

export function useResizablePanel({ storageKey, defaultWidth, minWidth, maxWidth }: Options) {
  const clamp = useCallback((w: number) => {
    const available = typeof window !== 'undefined'
      ? Math.max(minWidth, window.innerWidth - reservedPx())
      : maxWidth;
    return Math.round(Math.min(maxWidth, available, Math.max(minWidth, w)));
  }, [minWidth, maxWidth]);

  // Clamp the stored/default value on the way in too — the resize listener
  // alone would only correct it after the window actually resizes.
  const [width, setWidth] = useState(() => {
    let stored = defaultWidth;
    try {
      const raw = localStorage.getItem(storageKey);
      const n = raw ? parseInt(raw, 10) : NaN;
      if (Number.isFinite(n)) stored = n;
    } catch { /* ignore */ }
    return clamp(stored);
  });
  const [isResizing, setIsResizing] = useState(false);
  const [isDesktop, setIsDesktop] = useState(
    typeof window !== 'undefined' ? window.innerWidth >= DESKTOP_MIN_PX : false
  );

  const startX = useRef(0);
  const startWidth = useRef(0);

  useEffect(() => {
    const onResize = () => {
      setIsDesktop(window.innerWidth >= DESKTOP_MIN_PX);
      setWidth(w => clamp(w));
    };
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, [clamp]);

  const onResizeStart = useCallback((e: React.MouseEvent | React.TouchEvent) => {
    e.preventDefault();
    startX.current = 'touches' in e ? e.touches[0].clientX : e.clientX;
    startWidth.current = width;
    setIsResizing(true);
  }, [width]);

  useEffect(() => {
    if (!isResizing) return;

    const onMove = (e: MouseEvent | TouchEvent) => {
      const clientX = 'touches' in e
        ? (e as TouchEvent).touches[0].clientX
        : (e as MouseEvent).clientX;
      // The panel sits on the right edge, so dragging left (smaller X) widens it.
      setWidth(clamp(startWidth.current + (startX.current - clientX)));
    };
    const onUp = () => setIsResizing(false);

    document.addEventListener('mousemove', onMove);
    document.addEventListener('mouseup', onUp);
    document.addEventListener('touchmove', onMove, { passive: false });
    document.addEventListener('touchend', onUp);
    document.body.style.userSelect = 'none';
    document.body.style.cursor = 'col-resize';

    return () => {
      document.removeEventListener('mousemove', onMove);
      document.removeEventListener('mouseup', onUp);
      document.removeEventListener('touchmove', onMove);
      document.removeEventListener('touchend', onUp);
      document.body.style.userSelect = '';
      document.body.style.cursor = '';
    };
  }, [isResizing, clamp]);

  // Persist on release rather than once per mousemove frame.
  useEffect(() => {
    if (isResizing) return;
    try { localStorage.setItem(storageKey, String(width)); } catch { /* ignore */ }
  }, [isResizing, width, storageKey]);

  /** Spread onto the panel's root: inline width on desktop, nothing on mobile. */
  const widthStyle = isDesktop ? { width, minWidth, maxWidth } : undefined;

  return {
    width,
    widthStyle,
    isDesktop,
    isResizing,
    handleProps: { onMouseDown: onResizeStart, onTouchStart: onResizeStart },
  };
}

type HandleProps = ReturnType<typeof useResizablePanel>['handleProps'];

/** The grab strip on a panel's left edge — desktop split-screen only. */
export function ResizeHandle({ onMouseDown, onTouchStart }: HandleProps) {
  return (
    <div
      role="separator"
      aria-orientation="vertical"
      aria-label="调整面板宽度"
      title="拖动调整宽度"
      className="hidden lg:block absolute left-0 top-0 bottom-0 w-[6px] -ml-[3px] cursor-col-resize z-10
                 hover:bg-accent/30 active:bg-accent/40 transition-colors rounded-full"
      onMouseDown={onMouseDown}
      onTouchStart={onTouchStart}
    />
  );
}
