import { describe, expect, it } from 'vitest';
import type { Message } from '../types';
import { formatTokens, parseTokenUsage } from '../types';
import { deriveTurns } from './turns';
import { describeSchedule, formatDuration, formatRelative } from './schedule';

const msg = (role: Message['role'], content = ''): Message =>
  ({ id: Math.random().toString(36), role, content, segments: [], filesUrl: {}, picsUrl: [], isStreaming: false });

describe('deriveTurns', () => {
  it('makes one numbered turn per user question', () => {
    const turns = deriveTurns([msg('system'), msg('user', 'q1'), msg('assistant', 'a1'), msg('user', 'q2')]);
    expect(turns.map(t => [t.turnNumber, t.userMessage.content])).toEqual([[1, 'q1'], [2, 'q2']]);
  });

});

describe('token usage', () => {
  it('abbreviates counts', () => {
    expect(formatTokens(987)).toBe('987');
    expect(formatTokens(12345)).toBe('12.3K');
    expect(formatTokens(2_400_000)).toBe('2.4M');
  });

  it('accepts JSON strings and objects, rejects malformed shapes', () => {
    expect(parseTokenUsage('{"total_tokens": 10, "prompt_tokens": 7}')).toEqual({
      prompt_tokens: 7, completion_tokens: 0, total_tokens: 10, cached_tokens: 0, image_tokens: 0,
    });
    expect(parseTokenUsage({ total_tokens: 5, cached_tokens: 'x' })?.cached_tokens).toBe(0);
    for (const bad of [null, undefined, '', 'not json', '[]', { prompt_tokens: 1 }, { total_tokens: NaN }]) {
      expect(parseTokenUsage(bad)).toBeUndefined();
    }
  });
});

describe('schedule display', () => {
  it('describes each schedule type', () => {
    expect(describeSchedule({ type: 'once', run_at: '2026-10-24T08:30' } as never)).toBe('仅一次 · 10月24日 08:30');
    expect(describeSchedule({ type: 'daily', time: '08:00' } as never)).toBe('每天 08:00');
    expect(describeSchedule({ type: 'weekly', days: [4, 2, 0, 1, 3], time: '09:00' } as never)).toBe('工作日 09:00');
    expect(describeSchedule({ type: 'weekly', days: [6, 5], time: '09:00' } as never)).toBe('周末 09:00');
    expect(describeSchedule({ type: 'weekly', days: [0, 2], time: '09:00' } as never)).toBe('每周一、三 09:00');
    expect(describeSchedule({ type: 'monthly', day: 15, time: '07:00' } as never)).toBe('每月 15 日 07:00');
    expect(describeSchedule({ type: 'interval', hours: 48 } as never)).toBe('每 2 天');
    expect(describeSchedule({ type: 'interval', hours: 6 } as never)).toBe('每 6 小时');
  });

  it('formats relative times and durations', () => {
    const now = Date.parse('2026-10-23T12:00:00Z');
    expect(formatRelative('2026-10-23T12:00:30Z', now)).toBe('即将');
    expect(formatRelative('2026-10-23T11:57:00Z', now)).toBe('3 分钟前');
    expect(formatRelative('2026-10-23T14:00:00Z', now)).toBe('2 小时后');
    expect(formatRelative('garbage', now)).toBe('');
    expect(formatDuration(45)).toBe('45 秒');
    expect(formatDuration(125)).toBe('2 分 5 秒');
    expect(formatDuration(3720)).toBe('1 小时 2 分');
    expect(formatDuration(null)).toBe('');
  });
});
