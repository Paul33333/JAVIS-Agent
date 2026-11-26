import { describe, expect, it } from 'vitest';
import type { Segment } from '../types';
import { extractSources } from './sources';

const call = (i: number, command: string): Segment =>
  ({ type: 'tool_call', content: command, command, toolIndex: i, startTime: 0 });
const resp = (i: number, stdout: string): Segment => ({
  type: 'tool_resp', content: '', startTime: 0, toolIndex: i,
  responseText: JSON.stringify({ exit_code: 0, stdout, stderr: '' }),
});

describe('extractSources', () => {
  it('parses dra-search text blocks', () => {
    const stdout = [
      '--- Result 1 ---',
      'Title: First page',
      'URL: https://www.a.com/x',
      'Score: 0.9',
      'Content: snippet one',
      '--- Result 2 ---',
      'Title: Second',
      'URL: https://b.org/',
    ].join('\n');
    const out = extractSources([call(0, 'dra-search "q"'), resp(0, stdout)]);
    expect(out).toEqual([
      { url: 'https://www.a.com/x', host: 'a.com', title: 'First page', snippet: 'snippet one' },
      { url: 'https://b.org/', host: 'b.org', title: 'Second', snippet: undefined },
    ]);
  });

  it('keeps the snippet when the score line carries a date', () => {
    const stdout = [
      '--- Result 1 ---',
      'Title: First page',
      'URL: https://www.a.com/x',
      'Score: 0.9 | Date (est.): 2026-07-12',
      'Content: snippet one',
    ].join('\n');
    const out = extractSources([call(0, 'dra-search "q"'), resp(0, stdout)]);
    expect(out).toEqual([
      { url: 'https://www.a.com/x', host: 'a.com', title: 'First page', snippet: 'snippet one' },
    ]);
  });

  it('parses --output json, and recovers pairs from truncated json', () => {
    const arr = [{ url: 'https://a.com', title: 'A', content: 'ca' }, { url: 'https://b.com', title: 'B', content: 'cb' }];
    const full = extractSources([call(0, 'dra-search "q" --output json'), resp(0, JSON.stringify(arr))]);
    expect(full.map(s => s.title)).toEqual(['A', 'B']);

    const truncated = JSON.stringify(arr).slice(0, -20);
    const rec = extractSources([call(0, 'dra-search "q" --output json'), resp(0, truncated)]);
    expect(rec.map(s => s.host)).toContain('a.com');
  });

  it('adds URLs read via dra-open-url, preferring titled search entries', () => {
    const search = 'Title: Titled\nURL: https://a.com/p\n';
    const out = extractSources([
      call(0, 'dra-search "q"'), resp(0, search),
      call(1, 'dra-open-url https://a.com/p/ https://c.com/z'), resp(1, 'page text'),
    ]);
    expect(out).toHaveLength(2);
    expect(out.find(s => s.host === 'a.com')?.title).toBe('Titled');
    expect(out.find(s => s.host === 'c.com')?.title).toBeUndefined();
  });

  it('ignores output of commands that only mention dra-search', () => {
    const out = extractSources([call(0, 'grep dra-search log'), resp(0, 'Title: X\nURL: https://x.com\n')]);
    expect(out).toEqual([]);
  });
});
