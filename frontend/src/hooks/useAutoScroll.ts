import { useEffect, useRef, useCallback, useState } from 'react';
import { followAfterScroll, innerTakesScrollUp, isScrollUpKey } from '../utils/followScroll';

/** How long a scroll-up key holds off the snap, so its animation can start. */
const KEY_HOLD_MS = 250;

/**
 * Keep a scroll box at the bottom while new output arrives, until the user
 * scrolls up (rules in utils/followScroll.ts): the transcript, and the tool
 * panel's command box while a command streams in. `active` = whether new
 * output should be followed at all right now.
 *
 * Returns a callback `ref` for the box (the listeners attach whenever the box
 * appears, also after a first render without it), `containerRef` to read it,
 * whether it is following, a way back to the bottom, and `followLatest` for
 * when the user sends something (following resumes, as in any chat app).
 */
export function useAutoScroll<T extends HTMLElement = HTMLDivElement>(
  dependency: unknown, resetKey?: unknown, active = true,
) {
  const containerRef = useRef<T | null>(null);
  const [box, setBox] = useState<T | null>(null);
  const ref = useCallback((node: T | null) => {
    containerRef.current = node;
    setBox(node);
  }, []);
  const activeRef = useRef(active);
  activeRef.current = active;
  const following = useRef(true);
  const [isFollowing, setIsFollowing] = useState(true);
  // The snap to the bottom must not fight a dragged scrollbar or a key scroll.
  const dragging = useRef(false);
  const holdUntil = useRef(0);
  const frame = useRef(0);

  const setFollowing = useCallback((on: boolean) => {
    following.current = on;
    setIsFollowing(on);
  }, []);

  const snapToBottom = useCallback(() => {
    if (frame.current) return;
    frame.current = requestAnimationFrame(() => {
      frame.current = 0;
      const el = containerRef.current;
      if (!el || !activeRef.current || !following.current || dragging.current) return;
      if (performance.now() < holdUntil.current) return;
      el.scrollTop = el.scrollHeight;
    });
  }, []);

  useEffect(() => {
    const el = box;
    if (!el) return;
    let prevTop = el.scrollTop;
    let touchY: number | null = null;

    // Wheel and touch stop following before the scroll they start has moved
    // the view: that scroll is animated over several frames, and a snap
    // landing in between would cancel it.
    const userGoesUp = (target: EventTarget | null) => {
      if (el.scrollTop <= 0) return;  // nothing above to scroll to
      if (innerTakesScrollUp(target as HTMLElement | null, el)) return;
      setFollowing(false);
    };
    const onWheel = (e: WheelEvent) => {
      if (e.deltaY < 0 && !e.ctrlKey) userGoesUp(e.target);
    };
    const onTouchStart = (e: TouchEvent) => { touchY = e.touches[0]?.clientY ?? null; };
    const onTouchMove = (e: TouchEvent) => {
      const y = e.touches[0]?.clientY ?? null;
      if (touchY != null && y != null && y > touchY) userGoesUp(e.target);
      touchY = y;
    };
    // A key may be scrolling something else (or nothing), so it only holds
    // the snap off; the scroll it causes, if any, stops following.
    const onKeyDown = (e: KeyboardEvent) => {
      if (!isScrollUpKey(e.key) || e.altKey || e.ctrlKey || e.metaKey) return;
      const t = e.target as HTMLElement | null;
      if (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))) return;
      holdUntil.current = performance.now() + KEY_HOLD_MS;
    };
    // A press on the container itself, not on its content, is on the scrollbar.
    const onPointerDown = (e: PointerEvent) => { if (e.target === el) dragging.current = true; };
    const onPointerUp = () => { dragging.current = false; };

    // Catches every way of moving the view (keys, scrollbar, a jump to a turn,
    // the column handles forwarding the wheel) and resumes at the bottom.
    const onScroll = () => {
      const top = el.scrollTop;
      const next = followAfterScroll(following.current, prevTop, top, el.scrollHeight - top - el.clientHeight);
      prevTop = top;
      if (next !== following.current) setFollowing(next);
    };

    el.addEventListener('wheel', onWheel, { passive: true });
    el.addEventListener('touchstart', onTouchStart, { passive: true });
    el.addEventListener('touchmove', onTouchMove, { passive: true });
    el.addEventListener('pointerdown', onPointerDown);
    el.addEventListener('scroll', onScroll, { passive: true });
    window.addEventListener('keydown', onKeyDown);
    window.addEventListener('pointerup', onPointerUp);
    window.addEventListener('pointercancel', onPointerUp);
    return () => {
      el.removeEventListener('wheel', onWheel);
      el.removeEventListener('touchstart', onTouchStart);
      el.removeEventListener('touchmove', onTouchMove);
      el.removeEventListener('pointerdown', onPointerDown);
      el.removeEventListener('scroll', onScroll);
      window.removeEventListener('keydown', onKeyDown);
      window.removeEventListener('pointerup', onPointerUp);
      window.removeEventListener('pointercancel', onPointerUp);
      if (frame.current) cancelAnimationFrame(frame.current);
      frame.current = 0;
    };
  }, [box, setFollowing]);

  // Switching conversations must forget the previous one's scroll state:
  // without this, having scrolled up in conversation A leaves the new
  // conversation stuck at A's pixel offset instead of starting at the bottom.
  useEffect(() => {
    setFollowing(true);
    snapToBottom();
  }, [resetKey, setFollowing, snapToBottom]);

  useEffect(() => {
    if (active && following.current) snapToBottom();
  }, [dependency, active, snapToBottom]);

  /** Follow again from now on, wherever the view is: the user just sent
      something and expects to see it (and what answers it). Instant, like
      the snap that keeps following. */
  const followLatest = useCallback(() => {
    holdUntil.current = 0;
    setFollowing(true);
    snapToBottom();
  }, [setFollowing, snapToBottom]);

  const jumpToBottom = useCallback(() => {
    const el = containerRef.current;
    setFollowing(true);
    if (!el) return;
    const reduced = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
    el.scrollTo({ top: el.scrollHeight, behavior: reduced ? 'auto' : 'smooth' });
  }, [setFollowing]);

  return { ref, containerRef, isFollowing, jumpToBottom, followLatest };
}
