import { describe, expect, it } from 'vitest';
import { contextPercent, formatPercent, formatTokens, nearCompaction } from './contextUsage';

const usage = (tokens: number) => ({ tokens, window: 262_144, threshold: 160_000, compactions: 0 });

describe('contextPercent', () => {
  it('is the share of the window, not of the compaction point', () => {
    expect(contextPercent(usage(131_072))).toBe(50);
  });
  it('never passes 100, and survives a missing window', () => {
    expect(contextPercent(usage(999_999))).toBe(100);
    expect(contextPercent({ tokens: 5, window: 0, threshold: 0, compactions: 0 })).toBe(0);
  });
});

describe('formatPercent', () => {
  it('does not round a little down to nothing', () => {
    expect(formatPercent(0.4)).toBe('<1%');
    expect(formatPercent(0)).toBe('0%');
    expect(formatPercent(37.6)).toBe('38%');
  });
});

describe('formatTokens', () => {
  it('keeps small counts exact and large ones short', () => {
    expect(formatTokens(8_500)).toBe('8,500');
    expect(formatTokens(99_000)).toBe('9.9 万');
    expect(formatTokens(1_000_000)).toBe('100 万');
    expect(formatTokens(262_144)).toBe('26.2 万');
  });
});

describe('nearCompaction', () => {
  it('turns on shortly before the compaction point', () => {
    expect(nearCompaction(usage(130_000))).toBe(false);
    expect(nearCompaction(usage(136_000))).toBe(true);
  });
  it('stays off without a compaction point', () => {
    expect(nearCompaction({ tokens: 5, window: 10, threshold: 0, compactions: 0 })).toBe(false);
  });
});
