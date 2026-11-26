import { afterEach, describe, expect, it, vi } from 'vitest';
import { useJavisStore, type JavisTask } from './javisStore';

const task = (id: string, extra: Partial<JavisTask> = {}): JavisTask => ({
  id, title: id, status: 'done', conversation_id: `c-${id}`, full_access: true,
  created_at: '2026-11-18T00:00:00+00:00', started_at: null, finished_at: null,
  seen: false, summary: '', error: null, files: [], ...extra,
});

afterEach(() => {
  vi.unstubAllGlobals();
  useJavisStore.setState({ mainlineId: null, tasks: [], tasksLoaded: false });
});

describe('javis tasks store', () => {
  it('reads nothing for a non-owner (no main line)', async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    await useJavisStore.getState().fetchTasks();
    expect(fetchMock).not.toHaveBeenCalled();
    expect(useJavisStore.getState().tasksLoaded).toBe(false);
  });

  it('loads the list and marks ended tasks seen optimistically', async () => {
    useJavisStore.setState({ mainlineId: 'main' });
    const calls: [string, RequestInit | undefined][] = [];
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      calls.push([url, init]);
      const body = url.endsWith('/javis/tasks')
        ? { tasks: [task('a', { status: 'running' }), task('b')] } : { ok: true };
      return new Response(JSON.stringify(body), { status: 200 });
    }));
    await useJavisStore.getState().fetchTasks();
    expect(useJavisStore.getState().tasks.map(t => t.id)).toEqual(['a', 'b']);
    await useJavisStore.getState().markTasksSeen(['b']);
    expect(useJavisStore.getState().tasks.find(t => t.id === 'b')?.seen).toBe(true);
    const [url, init] = calls[calls.length - 1];
    expect(url).toBe('/api/javis/tasks/seen');
    expect(JSON.parse(String(init?.body))).toEqual({ ids: ['b'] });
    await useJavisStore.getState().markTasksSeen([]);
    expect(calls.length).toBe(2);                     // nothing to mark → no request
  });
});
