import { describe, expect, it } from 'vitest';
import { isEmptyPlan, parsePlan } from './plan';

const statuses = (content: string, running = true) => parsePlan(content, running).steps.map(s => s.status);

describe('parsePlan', () => {
  it('reads the checkbox spellings agents use', () => {
    const plan = parsePlan('# Plan\n- [x] a\n* [ ] b\n1. [X] c\n+ [ ] d\nprose\n- not a step', false);
    expect(plan.steps.map(s => s.text)).toEqual(['a', 'b', 'c', 'd']);
    expect(plan.resolved).toBe(2);
  });
  it('takes the first step not started as in progress', () => {
    expect(statuses('- [x] a\n- [ ] b\n- [ ] c')).toEqual(['done', 'doing', 'pending']);
  });
  it('prefers the step the agent marked itself', () => {
    expect(statuses('- [ ] a\n- [~] b\n- [ ] c')).toEqual(['pending', 'doing', 'pending']);
  });
  it('never takes a skipped step for the one in progress', () => {
    const plan = parsePlan('- [x] a\n- [-] b\n- [ ] c', true);
    expect(plan.steps.map(s => s.status)).toEqual(['done', 'skipped', 'doing']);
    expect(plan.doing).toBe(2);
    expect(plan.resolved).toBe(2);
  });
  it('has nothing in progress once the turn ended', () => {
    const plan = parsePlan('- [x] a\n- [~] b\n- [ ] c', false);
    expect(plan.doing).toBe(-1);
    expect(plan.steps.map(s => s.status)).toEqual(['done', 'pending', 'pending']);
  });
  it('has nothing in progress when every step is resolved', () => {
    const plan = parsePlan('- [x] a\n- [-] b', true);
    expect(plan.doing).toBe(-1);
    expect(plan.resolved).toBe(2);
  });
  it('handles a plan without steps', () => {
    expect(parsePlan('just notes', true)).toEqual({ steps: [], resolved: 0, doing: -1 });
  });
});

describe('isEmptyPlan', () => {
  it('skips blank content and the untouched template', () => {
    expect(isEmptyPlan('  \n')).toBe(true);
    expect(isEmptyPlan('# Task Journal\n\n## Task Plan\n')).toBe(true);
  });
  it('keeps a real plan, with or without checkboxes', () => {
    expect(isEmptyPlan('# Task Journal\n- [ ] a')).toBe(false);
    expect(isEmptyPlan('## 思路\n先查资料')).toBe(false);
  });
});
