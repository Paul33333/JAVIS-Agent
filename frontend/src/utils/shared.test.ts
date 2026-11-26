import { describe, expect, it } from 'vitest';
import { isLocalOnlyUrl, sharedSources } from './shared';

describe('sharedSources', () => {
  it('adds the host and normalizes empty fields', () => {
    expect(sharedSources([{ url: 'https://www.a.example.com/x', title: '标题', snippet: null }])).toEqual([
      { url: 'https://www.a.example.com/x', host: 'a.example.com', title: '标题', snippet: undefined },
    ]);
  });
  it('drops anything that is not http(s)', () => {
    expect(sharedSources([{ url: 'javascript:alert(1)' }, { url: 'data:text/html,x' }, { url: 'nonsense' }])).toEqual([]);
  });
  it('tolerates a missing list', () => {
    expect(sharedSources(undefined)).toEqual([]);
  });
});

describe('isLocalOnlyUrl', () => {
  it.each([
    'http://localhost:7860/share/a', 'http://127.0.0.1:7860/share/a', 'http://127.1.2.3/share/a',
    'http://[::1]:7860/share/a', 'http://0.0.0.0:7860/share/a',
  ])('%s is local', url => expect(isLocalOnlyUrl(url)).toBe(true));

  it.each([
    'https://research.example.com/share/a', 'http://192.168.1.20:7860/share/a', 'http://127.example.com/share/a', 'garbage',
  ])('%s is not', url => expect(isLocalOnlyUrl(url)).toBe(false));
});
