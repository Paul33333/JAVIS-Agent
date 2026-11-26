import type { Segment } from '../types';

/** A tool call's place in its parallel group (calls of one model round that
    the backend started together — see `parallelGroup` / `parallelSize`). */
export type ParallelPos = 'first' | 'mid' | 'last';

/** Where a tool_call segment sits in its parallel group; undefined for a call
    that ran alone (or a segment from before parallel rounds existed). */
export function parallelPosOf(seg: Segment): ParallelPos | undefined {
  const { parallelGroup: g, parallelSize: n, toolIndex: i } = seg;
  if (g == null || n == null || n < 2 || i == null) return undefined;
  if (i === g) return 'first';
  if (i === g + n - 1) return 'last';
  return i > g && i < g + n - 1 ? 'mid' : undefined;
}
