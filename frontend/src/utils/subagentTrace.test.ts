import { describe, expect, it } from 'vitest';
import type { SubagentTraceEvent } from '../types';
import { buildTrace, describeStep, latestActivity, mergeTraceEvents, rowAgents, settleTrace } from './subagentTrace';

const ev = (agent: string, seq: number, kind: SubagentTraceEvent['kind'], extra: Partial<SubagentTraceEvent> = {}): SubagentTraceEvent =>
  ({ agent, seq, kind, ts: 100 + seq, ...extra });

describe('mergeTraceEvents', () => {
  it('drops events it already has, keeps the array when nothing is new', () => {
    const a = [ev('a', 0, 'start'), ev('a', 1, 'text', { text: 'x' })];
    const merged = mergeTraceEvents(a, [ev('a', 1, 'text', { text: 'x' }), ev('a', 2, 'tool', { call: 'c' })]);
    expect(merged.map(e => e.seq)).toEqual([0, 1, 2]);
    expect(mergeTraceEvents(merged, [ev('a', 0, 'start')])).toBe(merged);
  });
});

describe('step labels', () => {
  it('a step\'s description is its label; the rules become the detail', () => {
    const m = buildTrace([
      ev('a', 0, 'start', { name: 'scout' }),
      ev('a', 1, 'tool', { call: 'c1', command: 'grep -rn x src', description: '查找 x' }),
      ev('a', 2, 'tool', { call: 'c2', command: 'dra-search "rust kernel"', description: '搜索' }),
      ev('a', 3, 'tool', { call: 'c3', command: 'ls' }),
    ]);
    const described = m.agents.a.steps.map(s => describeStep(s));
    expect(described.map(d => d.label)).toEqual(['查找 x', '搜索', 'ls']);
    expect(described.map(d => d.detail ?? null)).toEqual(['grep -rn x src', '搜索「rust kernel」', null]);
  });
});

describe('buildTrace', () => {
  const events: SubagentTraceEvent[] = [
    // out of order on purpose: a replay / the final read can interleave
    ev('a', 2, 'result', { call: 'c1', exit_code: 0, stdout: 'hits', duration: 1.5 }),
    ev('a', 0, 'start', { name: 'market', task: 'research EU' }),
    ev('a', 1, 'tool', { call: 'c1', command: 'dra-search "EU storage"' }),
    ev('a', 3, 'text', { text: 'Now a nested helper.\nsecond line' }),
    ev('a', 4, 'tool', { call: 'c2', command: 'dra-subagent helper --task "x"' }),
    ev('k', 0, 'start', { name: 'helper', parent: 'a', parent_call: 'c2' }),
    ev('k', 1, 'end', { status: 'done', tool_calls: 0, result: 'ok' }),
    ev('z', 0, 'start', { name: 'policy' }),
    ev('z', 1, 'end', { status: 'timeout', tool_calls: 7, elapsed: 30, result: 'partial' }),
  ];

  it('folds steps, results, nesting and status', () => {
    const m = buildTrace(events);
    expect(m.roots).toEqual(['a', 'z']);
    const a = m.agents.a;
    expect(a.name).toBe('market');
    expect(a.status).toBe('running');
    expect(a.toolCalls).toBe(2);
    expect(a.steps.map(s => s.kind)).toEqual(['tool', 'text', 'tool']);
    expect(a.steps[0].result?.stdout).toBe('hits');
    expect(a.steps[2].children).toEqual(['k']);
    expect(a.childIds).toEqual(['k']);
    expect(m.agents.z.status).toBe('timeout');
    expect(m.agents.z.toolCalls).toBe(7);
  });

  it('a result whose tool event was dropped still shows', () => {
    const m = buildTrace([ev('a', 0, 'start'), ev('a', 5, 'result', { call: 'gone', stdout: 'o' })]);
    expect(m.agents.a.steps).toHaveLength(1);
    expect(m.agents.a.steps[0].result?.stdout).toBe('o');
  });

  it('an orphan child (parent unknown) is a root', () => {
    const m = buildTrace([ev('k', 0, 'start', { parent: 'missing', parent_call: 'c' })]);
    expect(m.roots).toEqual(['k']);
  });

  it('latest activity: the running command, else the narration', () => {
    const m = buildTrace(events);
    const act = latestActivity(m.agents.a)!;
    expect(act.pending).toBe(true);
    expect(act.toolType).toBe('subagent');
    const textOnly = buildTrace([ev('a', 0, 'start'), ev('a', 1, 'text', { text: '\n  Planning the search\nmore' })]);
    expect(latestActivity(textOnly.agents.a)).toEqual({ label: 'Planning the search', toolType: null, pending: false });
    expect(describeStep({ kind: 'tool', ts: 0, command: '', children: [] }).label).toBe('（命令未记录）');
  });

  it('row agents: live model first, stored summary otherwise', () => {
    const m = buildTrace(events);
    expect(rowAgents(m, undefined).map(r => r.name)).toEqual(['market', 'policy']);
    const stored = rowAgents(null, [{ id: 'x', name: 'n', status: 'done', tool_calls: 3, elapsed: 12 }]);
    expect(stored[0]).toMatchObject({ name: 'n', toolCalls: 3, elapsed: 12, activity: null });
    expect(rowAgents(null, undefined)).toEqual([]);
  });
});

describe('settleTrace', () => {
  it('an agent still running when its turn ended is shown stopped, at its last event', () => {
    const m = buildTrace([
      ev('a', 0, 'start', { name: 'waiter' }),
      ev('a', 1, 'tool', { call: 'c', command: 'sleep 90' }),
      ev('b', 0, 'start', { name: 'done-one' }),
      ev('b', 1, 'end', { status: 'done' }),
    ]);
    const s = settleTrace(m);
    expect(s.agents.a.status).toBe('stopped');
    expect(s.agents.a.endTs).toBe(101);
    expect(s.agents.b.status).toBe('done');
    expect(latestActivity(s.agents.a)!.pending).toBe(true);   // the step itself never finished
    expect(settleTrace(s)).toBe(s);                            // nothing left to settle
  });
});
