import { describe, expect, it } from 'vitest';
import type { Segment } from '../../types';
import { scheduleProposals } from './ScheduleProposalCard';

describe('scheduleProposals', () => {
  it('collects the proposals of a message, in order', () => {
    const p = (id: string) => ({ id, name: id, prompt: 'p', schedule: { type: 'daily' as const, time: '09:00' },
                                 conversation_mode: 'new' as const });
    const segs: Segment[] = [
      { type: 'tool_call', content: 'x', startTime: 1, toolIndex: 0 },
      { type: 'tool_resp', content: '{}', startTime: 2, toolIndex: 0, scheduleProposal: p('a') },
      { type: 'answer', content: 'ok', startTime: 3 },
      { type: 'tool_resp', content: '{}', startTime: 4, toolIndex: 1, scheduleProposal: p('b') },
    ];
    expect(scheduleProposals(segs).map(x => x.id)).toEqual(['a', 'b']);
    expect(scheduleProposals([])).toEqual([]);
  });
});
