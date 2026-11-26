import { describe, expect, it } from 'vitest';
import type { Message } from '../types';
import {
  activeTurnIndex, dayKey, dayLabel, deriveTurns, groupTurns, isOwnTurn, outlineMode, startsNewDay, turnLabel,
  turnTitle,
} from './turns';

describe('turnTitle', () => {
  it('puts the question on one line', () => {
    expect(turnTitle('  first line\n\n  second\tline ')).toBe('first line second line');
  });
  it('caps what goes into the DOM', () => {
    expect(turnTitle('字'.repeat(500))).toHaveLength(200);
  });
  it('still labels a question with no text', () => {
    expect(turnTitle('  \n ')).toBe('（无文字内容）');
  });
});

describe('activeTurnIndex', () => {
  it('is the last question above the anchor', () => {
    expect(activeTurnIndex([-900, -100, 200, 900], 250, false)).toBe(2);
  });
  it('is the first turn before any question reaches the anchor', () => {
    expect(activeTurnIndex([400, 900], 250, false)).toBe(0);
  });
  it('is the last turn at the very bottom, even with a short answer', () => {
    expect(activeTurnIndex([-900, -100, 600], 250, true)).toBe(2);
  });
  it('skips questions that are not rendered', () => {
    expect(activeTurnIndex([-900, null, 600], 250, false)).toBe(0);
  });
  it('has nothing to mark without turns', () => {
    expect(activeTurnIndex([], 250, false)).toBe(-1);
  });
});

describe('outlineMode', () => {
  it('follows the room in the gutter when the user has not chosen', () => {
    expect(outlineMode(null, true, false)).toBe('card');
    expect(outlineMode(null, false, false)).toBe('rail');
  });
  it('honours an explicit choice', () => {
    expect(outlineMode('open', false, false)).toBe('card');
    expect(outlineMode('closed', true, false)).toBe('rail');
  });
  it('is always the rail beside an open panel', () => {
    expect(outlineMode('open', true, true)).toBe('rail');
    expect(outlineMode(null, true, true)).toBe('rail');
  });
});

// ── javis.md §P3.30: the main line's outline ────────────────────────────────

const at = (y: number, m: number, d: number, h = 12) => new Date(y, m - 1, d, h).getTime();
const um = (id: string, content: string, createdAt?: number, source?: Message['source']): Message => ({
  id, role: 'user', content, segments: [], filesUrl: {}, picsUrl: [], isStreaming: false, createdAt, source,
});

describe('event turns in the outline', () => {
  it('a finished task reads as its verb and title, without the time', () => {
    const m = um('1', '[任务完成 · 「Google Technical Writing One 课程精读」· 11-20 15:45] task `e1a5adfa` · /chat/ac869d2c7c67\n结果文件：outputs/a.md', 0, 'event');
    const l = turnLabel(m);
    expect(l.text).toBe('任务完成 · Google Technical Writing One 课程精读');
    expect(l.event?.kind).toBe('task');
    expect(l.event?.status).toBe('done');
  });
  it('a reminder reads as its note, not the sentence written for the model', () => {
    const m = um('1', '[定时提醒 · 11-16 17:20] 你之前用 dra-later 给自己设的跟进到点了：\n提醒先生去上厕所', 0, 'event');
    expect(turnLabel(m).text).toBe('定时提醒 · 提醒先生去上厕所');
  });
  it('scheduled runs, watches, several events, and a restart notice', () => {
    expect(turnLabel(um('1', '[定时任务「CUDA 每日复习」· 11-20 15:30]\n\n内容', 0, 'event')).text).toBe('定时任务 · CUDA 每日复习');
    expect(turnLabel(um('1', '[盯梢触发 · 11-18 13:55] 你设的盯梢 75f65d2723 条件满足了：价格低于 156', 0, 'event')).text)
      .toBe('盯梢触发 · 条件满足了：价格低于 156');
    const two = '[系统] 上一次处理下面这些事件时后端重启了。\n\n[任务失败 · 「A」· 11-20 15:34] task `x` · /chat/a\n\n[任务完成 · 「B」· 11-20 15:35] task `y` · /chat/b';
    const l = turnLabel(um('1', two, 0, 'event'));
    expect(l.text).toBe('任务失败 · A 等 2 件');
    expect(l.event?.status).toBe('failed');
  });
  it('typed turns and unparseable events keep their text', () => {
    expect(turnLabel(um('1', '帮我看看  这个')).text).toBe('帮我看看 这个');
    expect(turnLabel(um('1', 'plain', 0, 'event'))).toEqual({ text: 'plain' });
    expect(isOwnTurn(um('1', 'x'))).toBe(true);
    expect(isOwnTurn(um('1', 'x', 0, 'event'))).toBe(false);
    expect(isOwnTurn(um('1', 'x', 0, 'scheduled'))).toBe(false);
  });
});

describe('days in the outline', () => {
  const now = new Date(2026, 10, 20, 16);           // Fri 20 Nov 2026
  it('labels', () => {
    expect(dayLabel('2026-11-20', now)).toBe('今天');
    expect(dayLabel('2026-11-19', now)).toBe('昨天');
    expect(dayLabel('2026-11-18', now)).toBe('11月18日 周三');
    expect(dayLabel('2025-12-31', now)).toBe('2025年12月31日 周三');
    expect(dayKey(at(2026, 11, 3, 0))).toBe('2026-11-03');
  });
  const turns = deriveTurns([
    um('a', 'q1', at(2026, 11, 18)), um('b', '[定时提醒 · 11-19 09:30] x：\n喝水', at(2026, 11, 19, 9), 'event'),
    um('c', 'q2', at(2026, 11, 19, 10)), um('d', 'q3', at(2026, 11, 20)), um('e', 'q4 (running)'),
  ]);
  it('groups by day once the conversation spans several; a running turn joins the day before it', () => {
    const g = groupTurns(turns, false, now);
    expect(g.map(x => [x.label, x.items.map(i => i.index)])).toEqual([
      ['11月18日 周三', [0]], ['昨天', [1, 2]], ['今天', [3, 4]],
    ]);
  });
  it('only the owner\'s turns, keeping their indexes', () => {
    const g = groupTurns(turns, true, now);
    expect(g[1]).toEqual({ label: '昨天', items: [{ turn: turns[2], index: 2 }] });
  });
  it('one day: no labels', () => {
    const one = deriveTurns([um('a', 'q1', at(2026, 11, 20, 9)), um('b', 'q2', at(2026, 11, 20, 10))]);
    expect(groupTurns(one, false, now)).toEqual([{ label: null, items: [{ turn: one[0], index: 0 }, { turn: one[1], index: 1 }] }]);
  });
  it('rail gaps between days', () => {
    expect([0, 1, 2, 3, 4].map(i => startsNewDay(turns, i))).toEqual([false, true, false, true, false]);
  });
});
