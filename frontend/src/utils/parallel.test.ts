import { describe, expect, it } from 'vitest';
import type { Segment } from '../types';
import { parallelPosOf } from './parallel';

const call = (toolIndex: number, extra: Partial<Segment> = {}): Segment => ({
  type: 'tool_call', content: 'x', startTime: 0, toolIndex, ...extra,
});

describe('parallelPosOf', () => {
  it('places each call of a group', () => {
    const g = { parallelGroup: 4, parallelSize: 3 };
    expect(parallelPosOf(call(4, g))).toBe('first');
    expect(parallelPosOf(call(5, g))).toBe('mid');
    expect(parallelPosOf(call(6, g))).toBe('last');
  });

  it('is undefined for a lone call, an old segment, or a stray index', () => {
    expect(parallelPosOf(call(1))).toBeUndefined();
    expect(parallelPosOf(call(1, { parallelGroup: 1, parallelSize: 1 }))).toBeUndefined();
    expect(parallelPosOf(call(9, { parallelGroup: 4, parallelSize: 3 }))).toBeUndefined();
  });

  it('a pair has a first and a last, no middle', () => {
    const g = { parallelGroup: 2, parallelSize: 2 };
    expect([parallelPosOf(call(2, g)), parallelPosOf(call(3, g))]).toEqual(['first', 'last']);
  });
});
