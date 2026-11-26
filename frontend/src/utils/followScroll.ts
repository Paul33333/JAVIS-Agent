/**
 * Whether the transcript keeps following new output to the bottom.
 *
 * The old rule ("following while within 120px of the bottom") lost every slow
 * scroll-up during streaming: each streamed token snapped the view back to the
 * bottom before the user got 120px away, and wheel / trackpad scrolling is
 * animated over several frames, so even a fast flick rarely crossed it between
 * two tokens. Now any upward move stops following at once, and only reaching
 * the bottom again (or the 回到底部 button) resumes it.
 */

/** This close to the bottom counts as at the bottom (sub-pixel rounding). */
export const AT_BOTTOM_PX = 2;
/** Scrolling down to within this of the bottom resumes following. */
export const RESUME_PX = 32;

/** Following after a scroll event that moved the view from prevTop to top. */
export function followAfterScroll(
  following: boolean, prevTop: number, top: number, fromBottom: number,
): boolean {
  if (fromBottom <= AT_BOTTOM_PX) return true;
  if (top < prevTop) return false;
  if (top > prevTop && fromBottom <= RESUME_PX) return true;
  return following;
}

interface ScrollNode {
  scrollTop: number;
  parentElement: ScrollNode | null;
}

/** Is there a scrolled box between the target and the root that takes an
    upward wheel / swipe first (a capped thinking block, a wide code block)?
    Then the gesture scrolls that box, not the transcript. */
export function innerTakesScrollUp(target: ScrollNode | null, root: ScrollNode): boolean {
  for (let node = target; node && node !== root; node = node.parentElement) {
    if (node.scrollTop > 0) return true;
  }
  return false;
}

/** Keys that scroll a page up. */
export function isScrollUpKey(key: string): boolean {
  return key === 'ArrowUp' || key === 'PageUp' || key === 'Home';
}
