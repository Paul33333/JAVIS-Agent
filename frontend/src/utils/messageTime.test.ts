import { describe, expect, it } from 'vitest';
import { formatMessageTime, formatMessageTimeFull, parseServerTime } from './messageTime';

// Local-time constructors, so the tests hold in any time zone.
const at = (y: number, mo: number, d: number, h: number, mi: number, s = 0) =>
  new Date(y, mo - 1, d, h, mi, s).getTime();
const NOW = at(2026, 11, 9, 14, 30);

describe('formatMessageTime', () => {
  it('shows only the time today', () => {
    expect(formatMessageTime(at(2026, 11, 9, 0, 5), NOW)).toBe('00:05');
    expect(formatMessageTime(at(2026, 11, 9, 14, 8, 59), NOW)).toBe('14:08');
  });
  it('adds month and day earlier this year', () => {
    expect(formatMessageTime(at(2026, 11, 8, 23, 59), NOW)).toBe('11-08 23:59');
    expect(formatMessageTime(at(2026, 1, 2, 9, 0), NOW)).toBe('01-02 09:00');
  });
  it('the same day of another month is not today', () => {
    expect(formatMessageTime(at(2026, 10, 9, 14, 8), NOW)).toBe('10-09 14:08');
  });
  it('adds the year before this year', () => {
    expect(formatMessageTime(at(2025, 11, 9, 14, 8), NOW)).toBe('2025-11-09 14:08');
  });
});

describe('formatMessageTimeFull', () => {
  it('gives date, weekday and minute', () => {
    expect(formatMessageTimeFull(at(2026, 11, 7, 19, 8, 30))).toBe('2026-11-07 周六 19:08');
  });
});

describe('parseServerTime', () => {
  it('reads the column as written (ISO with an offset or Z)', () => {
    expect(parseServerTime('2026-11-09T06:06:26.138607+00:00')).toBe(Date.UTC(2026, 10, 9, 6, 6, 26, 138));
    expect(parseServerTime('2026-10-17T10:45:50.230Z')).toBe(Date.UTC(2026, 9, 17, 10, 45, 50, 230));
  });
  it('treats a time without an offset as UTC, not browser-local', () => {
    expect(parseServerTime('2026-11-09 06:06:26')).toBe(Date.UTC(2026, 10, 9, 6, 6, 26));
  });
  it('gives nothing for a missing or broken value', () => {
    expect(parseServerTime(null)).toBeUndefined();
    expect(parseServerTime('')).toBeUndefined();
    expect(parseServerTime('not a date')).toBeUndefined();
  });
});
