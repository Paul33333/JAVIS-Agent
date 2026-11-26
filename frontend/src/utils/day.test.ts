import { describe, expect, it } from 'vitest';
import { agenda, clock, dayLabel, dayMarks } from './day';
import { plainText } from './plainText';
import type { ScheduledTask } from '../types';

const now = new Date(2026, 10, 24, 12, 0).getTime();
const iso = (h: number, day = 24) => new Date(2026, 10, day, h, 0).toISOString();
const sched = (id: string, x: Partial<ScheduledTask>) =>
  ({ id, name: id, prompt: '', enabled: true, next_run_at: null, last_run: null, ...x }) as ScheduledTask;

describe('the day', () => {
  it('puts today’s runs, tasks, follow-ups and notices on one axis, in order', () => {
    const marks = dayMarks({
      scheduled: [sched('a', { next_run_at: iso(22), last_run: { status: 'succeeded', started_at: iso(9) } as never }),
                  sched('b', { next_run_at: iso(9, 25) })],
      tasks: [], mainlineId: 'm',
      followups: [{ id: 'f', note: '看 **X**', due: iso(15) }],
      notices: [{ id: 1, text: 'hi', conversation_id: null, created_at: iso(10) }, { id: 2, text: 'old', conversation_id: null, created_at: iso(10, 23) }],
    }, now);
    expect(marks.map(m => m.id)).toEqual(['run-a', 'no-1', 'fu-f', 'next-a']);
    expect(marks.map(m => m.state)).toEqual(['done', 'notice', 'next', 'next']);
    expect(marks[2].label).toBe('看 X');
  });
  it('agenda: enabled and still to come, a follow-up listed once', () => {
    const items = agenda({
      scheduled: [sched('late', { next_run_at: iso(9) }), sched('off', { next_run_at: iso(20), enabled: false }),
                  sched('f', { next_run_at: iso(18), created_by: 'agent', prompt: '跟进' })],
      followups: [{ id: 'f', note: '跟进', due: iso(18) }, { id: 'g', note: '早一点', due: iso(13) }],
    }, now);
    expect(items.map(i => [i.id, i.kind])).toEqual([['g', 'followup'], ['f', 'followup']]);
  });
  it('labels', () => {
    expect([23, 24, 25].map(d => dayLabel(new Date(2026, 10, d, 1).getTime(), now))).toEqual(['昨天', '今天', '明天']);
    expect(dayLabel(new Date(2026, 10, 27).getTime(), now)).toBe('11月27日 周五');
    expect(clock(new Date(2026, 10, 24, 9, 5).getTime())).toBe('09:05');
  });
});

describe('plainText', () => {
  it('drops the markdown, keeps the words', () => {
    expect(plainText('## 结果\n**完成**：`outputs/a.html`，见[报告](http://x)\n- 一\n- 二')).toBe('结果 完成：outputs/a.html，见报告 一 二');
    expect(plainText('a_b_c 与 2 * 3')).toBe('a_b_c 与 2 * 3');
    expect(plainText('x'.repeat(50), 10)).toBe(`${'x'.repeat(10)}…`);
    expect(plainText(null)).toBe('');
  });
});
