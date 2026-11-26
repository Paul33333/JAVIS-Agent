import { describe, expect, it } from 'vitest';
import { AT_BOTTOM_PX, RESUME_PX, followAfterScroll, innerTakesScrollUp, isScrollUpKey } from './followScroll';

describe('followAfterScroll', () => {
  it('stops following on the first pixels of an upward scroll', () => {
    // The old rule kept following until 120px away, so a streamed token
    // snapped every slow scroll-up back to the bottom.
    expect(followAfterScroll(true, 1000, 992, 8)).toBe(false);
  });
  it('keeps following at the bottom, even when shrinking content moved the view up', () => {
    expect(followAfterScroll(true, 1000, 700, 0)).toBe(true);
    expect(followAfterScroll(false, 1000, 700, AT_BOTTOM_PX)).toBe(true);
  });
  it('keeps following through the snap to the bottom and a long jump down', () => {
    expect(followAfterScroll(true, 200, 900, 400)).toBe(true);
  });
  it('resumes when the user scrolls back down near the bottom', () => {
    expect(followAfterScroll(false, 900, 950, RESUME_PX)).toBe(true);
  });
  it('stays detached while reading further up, in either direction', () => {
    expect(followAfterScroll(false, 400, 500, 600)).toBe(false);
    expect(followAfterScroll(false, 500, 400, 700)).toBe(false);
  });
  it('does not resume on an upward move inside the resume zone', () => {
    expect(followAfterScroll(false, 1000, 990, 20)).toBe(false);
  });
  it('changes nothing when the position did not move', () => {
    expect(followAfterScroll(false, 500, 500, 20)).toBe(false);
    expect(followAfterScroll(true, 500, 500, 300)).toBe(true);
  });
});

type Node = { scrollTop: number; parentElement: Node | null };
const chain = (...tops: number[]): Node[] => {
  const nodes: Node[] = [];
  let parent: Node | null = null;
  for (const scrollTop of tops) {
    const node: Node = { scrollTop, parentElement: parent };
    nodes.push(node);
    parent = node;
  }
  return nodes;  // nodes[0] is the root
};

describe('innerTakesScrollUp', () => {
  it('lets an inner scrolled box take the gesture', () => {
    const [root, , inner, leaf] = chain(500, 0, 120, 0);
    expect(innerTakesScrollUp(leaf, root)).toBe(true);
    expect(innerTakesScrollUp(inner, root)).toBe(true);
  });
  it('leaves it to the transcript when nothing inside is scrolled', () => {
    const [root, , , leaf] = chain(500, 0, 0, 0);
    expect(innerTakesScrollUp(leaf, root)).toBe(false);
  });
  it('ignores the transcript itself and anything outside it', () => {
    const [root] = chain(500);
    expect(innerTakesScrollUp(root, root)).toBe(false);
    expect(innerTakesScrollUp(null, root)).toBe(false);
  });
});

describe('isScrollUpKey', () => {
  it('knows the keys that scroll up', () => {
    expect(['ArrowUp', 'PageUp', 'Home'].every(isScrollUpKey)).toBe(true);
    expect(['ArrowDown', 'PageDown', 'End', ' ', 'a'].some(isScrollUpKey)).toBe(false);
  });
});
