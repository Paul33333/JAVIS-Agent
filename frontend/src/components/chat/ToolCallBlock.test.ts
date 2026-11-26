import { describe, expect, it } from 'vitest';
import type { Segment } from '../../types';
import { sameRowProps } from './ToolCallBlock';

const resp = (n: number): Segment => ({ type: 'tool_resp', content: `out ${n}`, startTime: n, toolIndex: n, exitCode: 0 });
const props = (responses: Segment[], extra: Record<string, unknown> = {}) => ({
  messageId: 'm', index: 1, command: 'ls', isPending: false, durationSec: 1, startTime: 0, responses, ...extra,
});

describe('tool row memo (sameRowProps)', () => {
  it('skips a settled row whose response array was rebuilt from the same segments', () => {
    // The parent rebuilds the arrays on every streamed token; the segments
    // themselves keep their identity.
    const a = resp(1);
    expect(sameRowProps(props([a]), props([a]))).toBe(true);
    expect(sameRowProps(props([]), props([]))).toBe(true);
  });

  it('re-renders when a response arrives or changes', () => {
    const a = resp(1);
    expect(sameRowProps(props([]), props([a]))).toBe(false);
    expect(sameRowProps(props([a]), props([{ ...a }]))).toBe(false);
  });

  it('re-renders when any other prop changes, added or dropped', () => {
    const a = resp(1);
    expect(sameRowProps(props([a]), props([a], { isPending: true }))).toBe(false);
    expect(sameRowProps(props([a]), props([a], { command: 'ls -la' }))).toBe(false);
    expect(sameRowProps(props([a], { traceId: 't' }), props([a]))).toBe(false);
  });
});
