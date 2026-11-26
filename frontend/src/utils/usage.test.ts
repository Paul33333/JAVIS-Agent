import { describe, expect, it } from 'vitest';
import {
  axisTokens, formatDate, formatMinutes, formatRate, inviteLink, niceCeiling, shortDay,
  sortSources, sourceLabel, unattendedShare, type SourceRow,
} from './usage';

describe('niceCeiling', () => {
  it('rounds up to a 1/2/5 step', () => {
    expect(niceCeiling(87)).toBe(100);
    expect(niceCeiling(120)).toBe(150);
    expect(niceCeiling(210_047)).toBe(250_000);
    expect(niceCeiling(4300)).toBe(5000);
    expect(niceCeiling(8001)).toBe(10000);
    expect(niceCeiling(2_400_000)).toBe(2_500_000);
  });
  it('axis labels drop a trailing .0 but keep real decimals', () => {
    expect(axisTokens(250_000)).toBe('250K');
    expect(axisTokens(1_500_000)).toBe('1.5M');
    expect(axisTokens(125_000)).toBe('125K');
    expect(axisTokens(0)).toBe('0');
  });
  it('keeps exact steps', () => {
    expect(niceCeiling(1000)).toBe(1000);
    expect(niceCeiling(200)).toBe(200);
  });
  it('gives an empty chart a usable scale', () => {
    expect(niceCeiling(0)).toBe(1);
    expect(niceCeiling(NaN)).toBe(1);
  });
});

describe('labels', () => {
  it('shortDay never shifts the date across time zones', () => {
    expect(shortDay('2026-11-04')).toBe('11/04');
  });
  it('formatRate distinguishes zero from nothing', () => {
    expect(formatRate(0)).toBe('0%');
    expect(formatRate(0.456)).toBe('46%');
    expect(formatRate(null)).toBe('—');
  });
  it('formatDate survives a missing or bad value', () => {
    expect(formatDate(null)).toBe('—');
    expect(formatDate('garbage')).toBe('—');
  });
});

describe('inviteLink', () => {
  it('encodes the code into the register URL', () => {
    expect(inviteLink('a-b_c', 'https://x.test')).toBe('https://x.test/register?invite=a-b_c');
    expect(inviteLink('a b', 'https://x.test')).toBe('https://x.test/register?invite=a%20b');
  });
});

const row = (source: SourceRow['source'], total_tokens: number): SourceRow => ({
  source, total_tokens, turns: 1, sandbox_seconds: 0, desktop_seconds: 0, today_turns: 0, today_tokens: 0,
});

describe('usage by origin (javis.md §P3.29)', () => {
  it('labels every origin, older rows included', () => {
    expect(sourceLabel('event')[0]).toBe('主线事件轮');
    expect(sourceLabel('javis_task')[0]).toBe('后台任务');
    expect(sourceLabel(null)[0]).toBe('未分来源');
  });
  it('shows the owner first, then the work nobody watches, unknown last', () => {
    const sorted = sortSources([row(null, 5), row('scheduled', 9), row('typed', 1), row('event', 3)]);
    expect(sorted.map(r => r.source)).toEqual(['typed', 'event', 'scheduled', null]);
  });
  it('the unattended share counts events, tasks and scheduled runs only', () => {
    expect(unattendedShare([row('typed', 60), row('event', 30), row('javis_task', 10)])).toBeCloseTo(0.4);
    expect(unattendedShare([row(null, 50), row('scheduled', 50)])).toBeCloseTo(0.5);
    expect(unattendedShare([])).toBeNull();
  });
  it('billed minutes', () => {
    expect(formatMinutes(0)).toBe('—');
    expect(formatMinutes(null)).toBe('—');
    expect(formatMinutes(30)).toBe('<1 分钟');
    expect(formatMinutes(725)).toBe('12 分钟');
    expect(formatMinutes(5400)).toBe('1.5 小时');
    expect(formatMinutes(7200)).toBe('2 小时');
  });
});
