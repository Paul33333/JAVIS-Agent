import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { Message } from '../types';
import { useChatStore } from './chatStore';
import { lastDbId, mergeTail, olderTurnMessage, rowToMessage } from './chat/conversationPage';
import { outputsShown } from '../components/javis/JavisFiles';
import type { JavisTask } from './javisStore';

const initial = useChatStore.getState();
const st = () => useChatStore.getState();

const row = (id: number, role: 'user' | 'assistant', extra: Record<string, unknown> = {}) => ({
  id, role, content: `${role}${id}`, segments: JSON.stringify([{ type: 'answer', content: `answer${id}` }]),
  files_url: '{}', pics_url: '[]', created_at: '2026-12-01T10:00:00+00:00', ...extra,
});

/** A fetch stub answering by URL; records every URL asked for. */
function stubFetch(answer: (url: string) => unknown) {
  const urls: string[] = [];
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    urls.push(url);
    return new Response(JSON.stringify(answer(url)));
  }));
  return urls;
}

beforeEach(() => {
  useChatStore.setState(initial, true);
  vi.stubGlobal('document', { visibilityState: 'hidden' });
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('conversation rows', () => {
  it('a row keeps its id, and an unloaded question names the same message', () => {
    const m = rowToMessage(row(7, 'assistant', { process: 'partial', source: 'event' }));
    expect(m).toMatchObject({ id: 'db-7', dbId: 7, processPartial: true, source: 'event' });
    expect(olderTurnMessage({ dbId: 7, content: 'q' }).id).toBe(m.id);
    expect(rowToMessage(row(8, 'assistant')).processPartial).toBeUndefined();
  });

  it("a refresh replaces what the page added itself after its newest row", () => {
    const loaded = [rowToMessage(row(1, 'user')), rowToMessage(row(2, 'assistant'))];
    const local: Message[] = [
      { id: 'x', role: 'user', content: 'sent here', segments: [], filesUrl: {}, picsUrl: [], isStreaming: false },
    ];
    const page = [...loaded, ...local];
    expect(lastDbId(page)).toBe(2);
    const fresh = [rowToMessage(row(3, 'user')), rowToMessage(row(4, 'assistant'))];
    expect(mergeTail(page, 2, fresh).map(m => m.id)).toEqual(['db-1', 'db-2', 'db-3', 'db-4']);
  });
});

describe('loading a conversation in pages', () => {
  it('opens on its last turns, with the earlier questions for the outline', async () => {
    const urls = stubFetch(() => ({
      conversation: { id: 'c' }, running: false,
      messages: [row(5, 'user'), row(6, 'assistant')],
      older: [{ id: 1, content: 'q1', source: null }, { id: 3, content: 'q3', source: 'event' }],
      files: { 'outputs/old.md': 'u' },
    }));
    await st().switchConversation('c');
    expect(urls[0]).toBe('/api/conversations/c?turns=30&light=1');
    expect(st().messages.map(m => m.id)).toEqual(['db-5', 'db-6']);
    expect(st().olderTurns.map(t => t.dbId)).toEqual([1, 3]);
    expect(st().files).toEqual({ 'outputs/old.md': 'u' });
  });

  it('a step back prepends, and a jump loads back to its turn in one request', async () => {
    useChatStore.setState({
      currentConversationId: 'c', messages: [rowToMessage(row(9, 'user')), rowToMessage(row(10, 'assistant'))],
      olderTurns: [1, 3, 5, 7].map(dbId => ({ dbId, content: `q${dbId}` })),
    });
    const urls = stubFetch(url => {
      const before = Number(new URL(url, 'http://x').searchParams.get('before'));
      const turns = Number(new URL(url, 'http://x').searchParams.get('turns'));
      const ids = [1, 3, 5, 7].filter(i => i < before).slice(-turns);
      return {
        messages: ids.flatMap(i => [row(i, 'user'), row(i + 1, 'assistant')]),
        older: [1, 3, 5, 7].filter(i => i < (ids[0] ?? before)).map(i => ({ id: i, content: `q${i}` })),
      };
    });
    expect(await st().loadOlder(1)).toBe(true);
    expect(urls[0]).toBe('/api/conversations/c?turns=1&before=9&light=1');
    expect(st().messages[0].id).toBe('db-7');
    expect(st().olderTurns.map(t => t.dbId)).toEqual([1, 3, 5]);
    expect(await st().loadThrough(3)).toBe(true);
    expect(urls[1]).toBe('/api/conversations/c?turns=2&before=7&light=1');
    expect(st().messages[0].id).toBe('db-3');
    expect(st().olderTurns.map(t => t.dbId)).toEqual([1]);
  });

  it('a folded process is fetched once, when it is opened', async () => {
    useChatStore.setState({
      currentConversationId: 'c',
      messages: [rowToMessage(row(2, 'assistant', { process: 'partial' }))],
    });
    const full = [{ type: 'think', content: 'all of it' }, { type: 'answer', content: 'a' }];
    const urls = stubFetch(() => ({ segments: JSON.stringify(full) }));
    const [a, b] = await Promise.all([st().loadProcess('db-2'), st().loadProcess('db-2')]);
    expect(a && b).toBe(true);
    expect(urls).toEqual(['/api/conversations/c/messages/2/segments']);
    expect(st().messages[0]).toMatchObject({ segments: full, processPartial: undefined });
  });

  it('a run elsewhere appends its rows instead of reloading the page', async () => {
    useChatStore.setState({
      currentConversationId: 'c', olderTurns: [{ dbId: 1, content: 'q1' }],
      messages: [rowToMessage(row(5, 'user')), rowToMessage(row(6, 'assistant'))],
    });
    const urls = stubFetch(() => ({ conversation: { id: 'c' }, messages: [row(7, 'user', { source: 'event' })], running: false }));
    await st().refreshConversation('c');
    expect(urls).toEqual(['/api/conversations/c?after=6&light=1']);
    expect(st().messages.map(m => m.id)).toEqual(['db-5', 'db-6', 'db-7']);
    expect(st().olderTurns).toHaveLength(1);
  });

  it('a refresh whose newest row is gone reloads the page', async () => {
    useChatStore.setState({ currentConversationId: 'c', messages: [rowToMessage(row(5, 'user'))] });
    const urls = stubFetch(url => (url.includes('after=')
      ? { messages: [], anchor_missing: true, running: false }
      : { conversation: { id: 'c' }, messages: [row(3, 'user')], older: [], running: false }));
    await st().refreshConversation('c');
    expect(urls).toEqual(['/api/conversations/c?after=5&light=1', '/api/conversations/c?turns=30&light=1']);
    expect(st().messages.map(m => m.id)).toEqual(['db-3']);
  });
});

describe('task outputs in the main line panel', () => {
  const task = (id: string, seen: boolean) => ({ id, seen, files: ['outputs/a.md'] }) as unknown as JavisTask;
  it('lists the newest few and the results not opened yet, never all of them', () => {
    const tasks = [task('a', true), task('b', true), task('c', true), task('d', true), task('e', false),
      ...Array.from({ length: 30 }, (_, i) => task(`old${i}`, true))];
    expect(outputsShown(tasks).map(t => t.id)).toEqual(['a', 'b', 'c', 'e']);
    const unread = Array.from({ length: 10 }, (_, i) => task(`n${i}`, false));
    expect(outputsShown(unread)).toHaveLength(6);
  });
});
