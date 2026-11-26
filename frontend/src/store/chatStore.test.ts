import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { Message, SSEEvent } from '../types';
import { flushDrafts } from './chat/composerDrafts';
import { buildHistory, useChatStore } from './chatStore';

const initial = useChatStore.getState();
const st = () => useChatStore.getState();
const ev = (e: Record<string, unknown>) => st().handleSSEEvent(e as unknown as SSEEvent);
const last = () => st().messages[st().messages.length - 1];

const msg = (role: Message['role'], extra: Partial<Message> = {}): Message => ({
  id: Math.random().toString(36).slice(2), role, content: '', segments: [], filesUrl: {}, picsUrl: [],
  isStreaming: false, ...extra,
});

/** A Response whose body streams `chunks` (SSE text) then ends. */
function sseResponse(chunks: string[]): Response {
  const enc = new TextEncoder();
  const body = new ReadableStream<Uint8Array>({
    start(c) {
      for (const ch of chunks) c.enqueue(enc.encode(ch));
      c.close();
    },
  });
  return new Response(body, { status: 200 });
}

beforeEach(() => {
  useChatStore.setState(initial, true);
  // The node test env has no DOM; `complete` reads document.visibilityState.
  vi.stubGlobal('document', { visibilityState: 'hidden' });
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('SSE event → segments', () => {
  it('starts an assistant message and merges consecutive chunks of one kind', () => {
    ev({ type: 'thinking', content: 'a' });
    ev({ type: 'thinking', content: 'b' });
    ev({ type: 'text', content: 'Hel' });
    ev({ type: 'text', content: 'lo' });
    const m = last();
    expect(m.role).toBe('assistant');
    expect(m.isStreaming).toBe(true);
    expect(m.content).toBe('Hello');
    expect(m.segments.map(s => [s.type, s.content])).toEqual([['think', 'ab'], ['answer', 'Hello']]);
  });

  it('builds a command from deltas, replaces it with the parsed call, then appends the response', () => {
    useChatStore.setState({ messages: [msg('assistant', { isStreaming: true })] });
    ev({ type: 'tool_call_delta', index: 0, content: 'ls ' });
    ev({ type: 'tool_call_delta', index: 0, content: '-la' });
    expect(last().segments[0]).toMatchObject({ type: 'tool_call', toolIndex: 0, command: 'ls -la' });
    ev({ type: 'tool_call', index: 0, command: 'ls -la /home/user' });
    ev({ type: 'tool_resp', index: 0, response: '{"exit_code": 2}', exit_code: 2, exec_time: 1.5 });
    const segs = last().segments;
    expect(segs).toHaveLength(2);
    expect(segs[0]).toMatchObject({ command: 'ls -la /home/user', content: 'ls -la /home/user' });
    expect(segs[1]).toMatchObject({ type: 'tool_resp', toolIndex: 0, exitCode: 2, execTime: 1.5 });
  });

  it('keeps a dra-schedule proposal on its tool_resp segment (the 定时任务草稿 card)', () => {
    useChatStore.setState({ messages: [msg('assistant', { isStreaming: true })] });
    const proposal = { id: 'ab'.repeat(16), name: '早报', prompt: '总结新闻',
                       schedule: { type: 'daily', time: '09:00' }, conversation_mode: 'new' };
    ev({ type: 'tool_call', index: 0, command: 'dra-schedule propose --name 早报 --prompt-file t.md --daily 09:00' });
    ev({ type: 'tool_resp', index: 0, response: '{"exit_code": 0}', exit_code: 0, schedule_proposal: proposal });
    ev({ type: 'tool_call', index: 1, command: 'ls' });
    ev({ type: 'tool_resp', index: 1, response: '{"exit_code": 0}', exit_code: 0 });
    const resps = last().segments.filter(s => s.type === 'tool_resp');
    expect(resps[0].scheduleProposal).toEqual(proposal);
    expect(resps[1]).not.toHaveProperty('scheduleProposal');
  });

  it('labels the calls of a parallel group, and only those', () => {
    useChatStore.setState({ messages: [msg('assistant', { isStreaming: true })] });
    // deltas stream first (no group known yet), then the parsed calls
    ev({ type: 'tool_call_delta', index: 3, content: 'dra-search a' });
    ev({ type: 'tool_call_delta', index: 4, content: 'dra-search b' });
    ev({ type: 'tool_call', index: 3, command: 'dra-search a', parallel_group: 3, parallel_size: 2 });
    ev({ type: 'tool_call', index: 4, command: 'dra-search b', parallel_group: 3, parallel_size: 2 });
    ev({ type: 'tool_call', index: 5, command: 'ls' });
    const calls = last().segments.filter(s => s.type === 'tool_call');
    expect(calls).toHaveLength(3);
    expect(calls[0]).toMatchObject({ toolIndex: 3, parallelGroup: 3, parallelSize: 2 });
    expect(calls[1]).toMatchObject({ toolIndex: 4, parallelGroup: 3, parallelSize: 2 });
    expect(calls[2].parallelGroup).toBeUndefined();
  });

  it('a bare newline between tool calls opens no answer segment', () => {
    useChatStore.setState({ messages: [msg('assistant', { isStreaming: true })] });
    ev({ type: 'text', content: '同时查两个城市。\n\n' });
    ev({ type: 'tool_call_delta', index: 1, content: 'dra-search a' });
    ev({ type: 'text', content: '\n' });           // what vLLM streams here for Qwen
    ev({ type: 'tool_call_delta', index: 2, content: 'dra-search b' });
    expect(last().segments.map(s => s.type)).toEqual(['answer', 'tool_call', 'tool_call']);
    // real text after a tool call still opens a new answer
    ev({ type: 'text', content: '\n\n结果如下' });
    expect(last().segments.map(s => s.type)).toEqual(['answer', 'tool_call', 'tool_call', 'answer']);
    expect(last().segments[3].content).toBe('\n\n结果如下');
  });

  it('keeps at most one plan segment (upsert)', () => {
    useChatStore.setState({ messages: [msg('assistant', { isStreaming: true })] });
    ev({ type: 'plan_update', content: '- [ ] a' });
    ev({ type: 'text', content: 'x' });
    ev({ type: 'plan_update', content: '- [x] a' });
    const plans = last().segments.filter(s => s.type === 'plan');
    expect(plans).toEqual([expect.objectContaining({ content: '- [x] a' })]);
  });

  it('records a compaction divider with its stats', () => {
    useChatStore.setState({ messages: [msg('assistant', { isStreaming: true })] });
    ev({ type: 'context_compacted', mode: 'summary', rounds: 3, before: 100, after: 20, tail_rounds: 1, note: 'n' });
    const seg = last().segments[0];
    expect(seg.type).toBe('compaction');
    expect(JSON.parse(seg.content)).toMatchObject({ mode: 'summary', rounds: 3, note: 'n', note_chars: 1, compaction_id: null });
  });

  it('dates segments by the server event time on replay', () => {
    const past = Date.now() / 1000 - 300;
    ev({ type: 'thinking', content: 'x', ts: past });
    expect(last().segments[0].startTime).toBeCloseTo(past, 3);
    // An event time in the future is clamped to now.
    ev({ type: 'text', content: 'y', ts: Date.now() / 1000 + 600 });
    expect(last().segments[1].startTime).toBeLessThanOrEqual(Date.now() / 1000);
  });

  it('ignores per-turn events when no assistant message exists', () => {
    useChatStore.setState({ messages: [msg('user')] });
    ev({ type: 'plan_update', content: 'p' });
    ev({ type: 'context_compacted', mode: 'trim', rounds: 1, before: 1, after: 1, tail_rounds: 1 });
    expect(st().messages).toHaveLength(1);
  });
});

describe('streamed tokens: one store update per frame', () => {
  /** A visible tab with animation frames we run by hand. */
  function withFrames() {
    const frames: FrameRequestCallback[] = [];
    vi.stubGlobal('document', { visibilityState: 'visible' });
    vi.stubGlobal('requestAnimationFrame', (cb: FrameRequestCallback) => frames.push(cb));
    vi.stubGlobal('cancelAnimationFrame', () => { frames.length = 0; });
    return () => { const run = frames.splice(0); run.forEach(cb => cb(0)); };
  }

  it('holds tokens until the frame, then applies them merged in one update', () => {
    const frame = withFrames();
    useChatStore.setState({ currentConversationId: 'c1', messages: [msg('assistant', { isStreaming: true })] });
    let updates = 0;
    const unsub = useChatStore.subscribe(() => { updates++; });
    for (const c of ['a', 'b', 'c']) ev({ type: 'thinking', content: c });
    ev({ type: 'text', content: 'Hel' });
    ev({ type: 'text', content: 'lo' });
    expect(last().segments).toHaveLength(0);
    frame();
    unsub();
    expect(last().segments.map(x => [x.type, x.content])).toEqual([['think', 'abc'], ['answer', 'Hello']]);
    expect(updates).toBe(2);  // one per run, rendered together; was one per token
  });

  it('applies held tokens before any other event, so the order is kept', () => {
    withFrames();
    useChatStore.setState({ currentConversationId: 'c1', messages: [msg('assistant', { isStreaming: true })] });
    ev({ type: 'thinking', content: 'plan' });
    ev({ type: 'tool_call_delta', index: 0, content: 'ls ' });
    ev({ type: 'tool_call_delta', index: 0, content: '-la' });
    ev({ type: 'tool_call', index: 0, command: 'ls -la' });
    expect(last().segments.map(x => [x.type, x.content])).toEqual([['think', 'plan'], ['tool_call', 'ls -la']]);
  });

  it('dates a segment by its first token, also on replay', () => {
    const frame = withFrames();
    useChatStore.setState({ currentConversationId: 'c1', messages: [msg('assistant', { isStreaming: true })] });
    const past = Date.now() / 1000 - 300;
    ev({ type: 'thinking', content: 'x', ts: past });
    ev({ type: 'thinking', content: 'y', ts: past + 5 });
    frame();
    expect(last().segments[0].startTime).toBeCloseTo(past, 3);
  });

  it('drops tokens of a conversation the user has left', () => {
    const frame = withFrames();
    useChatStore.setState({ currentConversationId: 'c1', messages: [msg('assistant', { isStreaming: true })] });
    ev({ type: 'text', content: 'late' });
    useChatStore.setState({ currentConversationId: 'c2', messages: [msg('assistant', { isStreaming: true })] });
    frame();
    expect(last().segments).toHaveLength(0);
  });

  it('stopping applies what already arrived', () => {
    withFrames();
    useChatStore.setState({ currentConversationId: 'c1', messages: [msg('assistant', { isStreaming: true })] });
    ev({ type: 'text', content: 'partial answer' });
    st().stopStream();
    expect(last()).toMatchObject({ isStreaming: false, content: 'partial answer' });
  });

  it('a hidden tab still applies them, on a timer', () => {
    vi.useFakeTimers();
    try {
      vi.stubGlobal('requestAnimationFrame', () => { throw new Error('no frames in a hidden tab'); });
      useChatStore.setState({ currentConversationId: 'c1', messages: [msg('assistant', { isStreaming: true })] });
      ev({ type: 'thinking', content: 'bg' });
      expect(last().segments).toHaveLength(0);
      vi.advanceTimersByTime(150);
      expect(last().segments[0]).toMatchObject({ type: 'think', content: 'bg' });
    } finally {
      vi.useRealTimers();
    }
  });
});

describe('turn end', () => {
  it('complete settles the message, merges files and clears the turn family', () => {
    useChatStore.setState({
      messages: [msg('user'), msg('assistant', { isStreaming: true })],
      isStreaming: true, files: { 'outputs/old.md': 'u0' },
      desktopStreamUrl: 'vnc://secret', desktopOpen: true, takeoverActive: true,
      humanRequest: { requestId: 'r', kind: 'question', prompt: 'q', options: [], timeout: 1, defaultAnswer: '', startedAt: 0 },
    });
    ev({
      type: 'complete', answer: 'Final', ok: true, segments: [{ type: 'answer', content: 'Final', startTime: 1 }],
      files_url: { 'outputs/new.md': 'u1' }, pics_url: [], search_count: 2, processing_time: 3,
      token_usage: { total_tokens: 10 },
    });
    const s = st();
    expect(s.isStreaming).toBe(false);
    expect(s.files).toEqual({ 'outputs/old.md': 'u0', 'outputs/new.md': 'u1' });
    expect(last()).toMatchObject({ content: 'Final', isStreaming: false, searchCount: 2, filesUrl: { 'outputs/new.md': 'u1' } });
    expect(last().tokenUsage?.total_tokens).toBe(10);
    expect(last().error).toBeUndefined();
    expect([s.desktopStreamUrl, s.desktopOpen, s.takeoverActive, s.humanRequest]).toEqual([null, false, false, null]);
  });

  it('a failed turn is flagged, keeping its narration', () => {
    useChatStore.setState({ messages: [msg('assistant', { isStreaming: true })], isStreaming: true });
    ev({ type: 'complete', answer: 'narration', ok: false, error: '⚠️ 500', segments: [], files_url: {}, pics_url: [] });
    expect(last()).toMatchObject({ content: 'narration', error: '⚠️ 500', isStreaming: false });
  });

  it('an error before the first token still produces a visible assistant message', () => {
    useChatStore.setState({ messages: [msg('user')], isStreaming: true });
    ev({ type: 'error', message: 'boom' });
    expect(st().messages).toHaveLength(2);
    expect(last()).toMatchObject({ role: 'assistant', error: 'boom', isStreaming: false });
    expect(st().isStreaming).toBe(false);
  });

  it('stopStream drops an empty placeholder but keeps a partial answer', () => {
    useChatStore.setState({ messages: [msg('user'), msg('assistant', { isStreaming: true })], isStreaming: true });
    st().stopStream();
    expect(st().messages).toHaveLength(1);

    useChatStore.setState({
      messages: [msg('user'), msg('assistant', { isStreaming: true, segments: [{ type: 'answer', content: 'x', startTime: 0 }] })],
      isStreaming: true,
    });
    st().stopStream();
    expect(last()).toMatchObject({ role: 'assistant', isStreaming: false });
  });

  it('stopStream cancels the detached run server-side', () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response('{}'));
    vi.stubGlobal('fetch', fetchMock);
    useChatStore.setState({ currentConversationId: 'c1', isStreaming: true, messages: [msg('assistant', { isStreaming: true })] });
    st().stopStream();
    expect(fetchMock).toHaveBeenCalledWith('/api/runs/c1/cancel', expect.objectContaining({ method: 'POST' }));
  });
});

describe('human requests and the desktop', () => {
  it('a question card is set and cleared by the server', () => {
    ev({ type: 'human_request', active: true, request_id: 'r1', kind: 'question', prompt: '选哪个？', options: ['A', 'B'], timeout: 60 });
    expect(st().humanRequest).toMatchObject({ requestId: 'r1', kind: 'question', options: ['A', 'B'], timeout: 60 });
    ev({ type: 'human_request', active: false });
    expect(st().humanRequest).toBeNull();
  });

  it('a desktop hand-off opens the desktop over a preview', () => {
    useChatStore.setState({ previewFile: { name: 'a', url: 'u' } });
    ev({ type: 'human_request', active: true, request_id: 'r2', kind: 'desktop', prompt: '请登录' });
    expect(st()).toMatchObject({ desktopOpen: true, previewFile: null });
    expect(st().humanRequest?.kind).toBe('desktop');
  });

  it('a takeover the server ended drops our control URL', () => {
    useChatStore.setState({ desktopControlUrl: 'ctl', takeoverActive: true });
    ev({ type: 'desktop_takeover', active: false });
    expect(st()).toMatchObject({ desktopControlUrl: null, takeoverActive: false });
  });

  it('the desktop stream auto-opens once per URL', () => {
    ev({ type: 'desktop_stream', url: 'vnc://a' });
    expect(st().desktopOpen).toBe(true);
    st().closeDesktop();
    ev({ type: 'desktop_stream', url: 'vnc://a' });
    expect(st().desktopOpen).toBe(false);
  });

  it('a failed answer keeps the card and shows an error', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('', { status: 500 })));
    useChatStore.setState({
      currentConversationId: 'c1',
      humanRequest: { requestId: 'r', kind: 'question', prompt: 'q', options: [], timeout: 1, defaultAnswer: '', startedAt: 0 },
    });
    expect(await st().answerHumanRequest('answered', 'x')).toBe(false);
    expect(st().humanRequest?.requestId).toBe('r');
    expect(st().humanRequestError).toBe('提交失败，请重试');
  });
});

describe('mid-run steering and background sub-agents', () => {
  const running = () => useChatStore.setState({
    currentConversationId: 'c1', isStreaming: true,
    messages: [msg('user'), msg('assistant', { isStreaming: true })],
  });

  it('sendSteer posts to the running turn and tracks it until the agent reads it', async () => {
    running();
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ ok: true, id: 's1' })));
    vi.stubGlobal('fetch', fetchMock);
    expect(await st().sendSteer(' 只看美国 ')).toBe(true);
    expect(fetchMock).toHaveBeenCalledWith('/api/conversations/c1/steer', expect.objectContaining({
      method: 'POST', body: JSON.stringify({ text: '只看美国' }),
    }));
    expect(st().pendingSteers).toEqual([{ id: 's1', text: '只看美国' }]);
    ev({ type: 'user_steer', steer_id: 's1', text: '只看美国' });
    expect(st().pendingSteers).toEqual([]);
    expect(last().segments).toEqual([expect.objectContaining({ type: 'steer', content: '只看美国', steerId: 's1' })]);
    // a replay after re-attach does not duplicate it
    ev({ type: 'user_steer', steer_id: 's1', text: '只看美国' });
    expect(last().segments.filter(s => s.type === 'steer')).toHaveLength(1);
  });

  it('sendSteer reports a run that could not take it', async () => {
    running();
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify({ ok: false, reason: 'closed' }))));
    expect(await st().sendSteer('x')).toBe(false);
    expect(st().pendingSteers).toEqual([]);
    useChatStore.setState({ isStreaming: false });
    expect(await st().sendSteer('x')).toBe(false);
  });

  it('messages the agent never read go back to the composer when the turn ends', () => {
    running();
    useChatStore.setState({ pendingSteers: [{ id: 's1', text: '再查欧洲' }] });
    ev({ type: 'complete', answer: 'A', segments: [], files_url: {}, pics_url: [], ok: true });
    expect(st().pendingSteers).toEqual([]);
    expect(st().composerText).toBe('再查欧洲');
  });

  it('steer_unapplied hands the texts back', () => {
    running();
    useChatStore.setState({ pendingSteers: [{ id: 's9', text: 'late' }] });
    ev({ type: 'steer_unapplied', items: [{ steer_id: 's9', text: 'late' }] });
    expect(st().pendingSteers).toEqual([]);
    expect(st().composerText).toBe('late');
  });

  it('tracks background sub-agents and records their notices in the feed', () => {
    running();
    ev({ type: 'bg_agent', name: 'mkt', status: 'running', started_at: 100, finished_at: null, tool_calls: 0, runs: 1 });
    expect(st().bgAgents.mkt).toMatchObject({ status: 'running', startedAt: 100 });
    ev({ type: 'bg_agent', name: 'mkt', status: 'done', started_at: 100, finished_at: 160, tool_calls: 12, runs: 1 });
    expect(st().bgAgents.mkt).toMatchObject({ status: 'done', toolCalls: 12 });
    ev({ type: 'bg_agent_notice', name: 'mkt', status: 'done', tool_calls: 12, elapsed: 60, work_dir: '/w', runs: 1 });
    const seg = last().segments[0];
    expect(seg.type).toBe('notice');
    expect(JSON.parse(seg.content)).toEqual({ name: 'mkt', status: 'done', tool_calls: 12, elapsed: 60, work_dir: '/w', runs: 1 });
    ev({ type: 'complete', answer: 'A', segments: [], files_url: {}, pics_url: [], ok: true });
    expect(st().bgAgents).toEqual({});
  });
});

describe('right-side panels', () => {
  it('auto-opens the tool panel on the first tool call of a streaming turn only', () => {
    useChatStore.setState({ isStreaming: true, messages: [msg('assistant', { id: 'm1', isStreaming: true })] });
    ev({ type: 'tool_call', index: 0, command: 'ls' });
    expect(st()).toMatchObject({ toolDetail: { messageId: 'm1', toolIndex: 0 }, toolDetailAuto: true, autoOpenedThisTurn: true });
    st().closeToolDetail();
    ev({ type: 'tool_call', index: 1, command: 'pwd' });
    expect(st().toolDetail).toBeNull();
  });

  it('closing an auto-opened panel opts out; closing a clicked one does not', () => {
    useChatStore.setState({ toolDetail: { messageId: 'm', toolIndex: 0 }, toolDetailAuto: true, autoOpenToolDetail: true });
    st().closeToolDetail();
    expect(st().autoOpenToolDetail).toBe(false);
    useChatStore.setState({ autoOpenToolDetail: true });
    st().openToolDetail('m', 1);
    st().closeToolDetail();
    expect(st().autoOpenToolDetail).toBe(true);
  });

  it('never auto-opens over a preview or an open workspace', () => {
    useChatStore.setState({ isStreaming: true, messages: [msg('assistant', { isStreaming: true })], previewFile: { name: 'a', url: 'u' } });
    st().maybeAutoOpenToolDetail(0);
    expect(st().toolDetail).toBeNull();
  });

  it('an explicit open clears whatever outranks it', () => {
    useChatStore.setState({ previewFile: { name: 'a', url: 'u' }, toolDetail: { messageId: 'm', toolIndex: 0 }, desktopOpen: true });
    st().openWorkspace();
    expect(st()).toMatchObject({ workspaceOpen: true, previewFile: null, toolDetail: null, desktopOpen: false });
    useChatStore.setState({ previewFile: { name: 'a', url: 'u' } });
    st().openToolDetail('m', 2);
    expect(st()).toMatchObject({ previewFile: null, toolDetail: { messageId: 'm', toolIndex: 2 } });
  });
});

describe('re-attaching to a detached run', () => {
  it('replays the run from the offset, filtered to the open conversation', async () => {
    const fetchMock = vi.fn(async (url: string) => {
      if (url.startsWith('/api/runs/c1')) {
        return sseResponse([
          ': now 1000\n',
          'data: {"type": "text", "content": "Hi", "ts": 999}\n\n',
          ': keepalive\n\n',
          'data: {"type": "complete", "answer": "Hi", "ok": true, "segments": [], "files_url": {}, "pics_url": []}\n\n',
          'data: [DONE]\n\n',
        ]);
      }
      return new Response(JSON.stringify({ conversations: [] }));
    });
    vi.stubGlobal('fetch', fetchMock);
    useChatStore.setState({ currentConversationId: 'c1', messages: [msg('user'), msg('assistant', { isStreaming: true })] });
    await st().resumeRun('c1', 3);
    expect(fetchMock.mock.calls[0][0]).toBe('/api/runs/c1?after=3');
    expect(last()).toMatchObject({ content: 'Hi', isStreaming: false });
    expect(st().isStreaming).toBe(false);
    expect(st().isRecovering).toBe(false);
  });

  it('does not apply events once the user has switched away', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => sseResponse([
      'data: {"type": "text", "content": "late"}\n\n', 'data: [DONE]\n\n',
    ])));
    useChatStore.setState({ currentConversationId: 'other', messages: [] });
    await st().resumeRun('c1', 0);
    expect(st().messages).toEqual([]);
  });
});

describe('history and conversations', () => {
  it('buildHistory skips failed turns', () => {
    const h = buildHistory([
      msg('user', { content: 'q1' }), msg('assistant', { content: 'a1' }),
      msg('user', { content: 'q2' }), msg('assistant', { content: 'narration', error: 'x' }),
    ]);
    expect(h).toEqual([{ role: 'user', content: 'q1' }, { role: 'assistant', content: 'a1' }, { role: 'user', content: 'q2' }]);
  });

  it('a list refresh without the open conversation means it was deleted elsewhere', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ conversations: [{ id: 'b', title: 'B' }] }))));
    useChatStore.setState({
      currentConversationId: 'a', conversations: [{ id: 'a' }, { id: 'b' }] as never,
      messages: [msg('user')],
    });
    await st().fetchConversations();
    expect(st()).toMatchObject({ currentConversationId: null, removedConversationId: 'a', messages: [] });
  });

  it('a conversation typed into the URL that the list never had is not "deleted"', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ conversations: [] }))));
    useChatStore.setState({ currentConversationId: 'foreign', conversations: [], messages: [msg('user')] });
    await st().fetchConversations();
    expect(st().currentConversationId).toBe('foreign');
  });

  it('batch archive rolls back exactly the refused ids', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ done: ['a'], failed: [{ id: 'b', error: 'not_found' }] }))));
    useChatStore.setState({ conversations: [{ id: 'a', archived: false }, { id: 'b', archived: false }] as never });
    await st().batchConversations('archive', ['a', 'b']);
    expect(st().conversations.map(c => [c.id, !!c.archived])).toEqual([['a', true], ['b', false]]);
  });

  it('enterDraft resets to an empty draft for a project', () => {
    useChatStore.setState({ currentConversationId: 'a', messages: [msg('user')], files: { x: 'y' } });
    st().enterDraft('p1');
    expect(st()).toMatchObject({ currentConversationId: null, draftProjectId: 'p1', messages: [], files: {} });
  });
});

describe('model info and reasoning effort', () => {
  const DEEP = { name: 'model-with-levels', reasoning_efforts: ['low', 'medium', 'xhigh'], default_reasoning_effort: 'medium' };
  const DS = { name: 'deepseek-flash', reasoning_efforts: [], default_reasoning_effort: null };

  async function sendWith(model: string) {
    const bodies: Record<string, unknown>[] = [];
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url === '/api/DeepResearchAgent') {
        bodies.push(JSON.parse(String(init?.body)));
        return sseResponse(['data: {"type": "complete", "answer": "ok", "ok": true, "segments": [], "files_url": {}, "pics_url": []}\n\n', 'data: [DONE]\n\n']);
      }
      return new Response(JSON.stringify({ conversations: [] }));
    }));
    useChatStore.setState({ currentConversationId: 'c1', messages: [msg('user', { content: 'q' })] });
    await st().startStream('q', [], model);
    return bodies[0];
  }

  it('loads the deployment\'s models and selects its default', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify(
      { default_model: DEEP.name, models: [DEEP, DS] }))));
    useChatStore.setState({ models: [], selectedModel: '' });
    await st().loadModelInfo();
    expect(st().models.map(m => m.name)).toEqual([DEEP.name, DS.name]);
    expect(st().selectedModel).toBe(DEEP.name);
    // a pick that is still offered survives a reload
    useChatStore.setState({ selectedModel: DS.name });
    await st().loadModelInfo();
    expect(st().selectedModel).toBe(DS.name);
  });

  it('rides the turn for a model with the knob', async () => {
    useChatStore.setState({ models: [DEEP, DS] });
    st().setThinkingEffort('xhigh');
    expect(await sendWith(DEEP.name)).toMatchObject({ model_name: DEEP.name, thinking_effort: 'xhigh', stream: true });
    expect(last()).toMatchObject({ content: 'ok', isStreaming: false });
  });

  it('falls back to the model default for a level it does not offer', async () => {
    useChatStore.setState({ models: [DEEP] });
    st().setThinkingEffort('high');
    expect(await sendWith(DEEP.name)).toMatchObject({ thinking_effort: 'medium' });
  });

  it('is not sent for a model without the knob', async () => {
    useChatStore.setState({ models: [DEEP, DS] });
    st().setThinkingEffort('xhigh');
    const body = await sendWith(DS.name);
    expect(body).toMatchObject({ model_name: DS.name });
    expect(body).not.toHaveProperty('thinking_effort');
  });
});

describe('tool_call descriptions', () => {
  const toolSegs = () => last().segments.filter(s => s.type === 'tool_call');

  it('written first: it opens the row, the command streams into it', () => {
    useChatStore.setState({ messages: [msg('user', { content: 'q' })] });
    ev({ type: 'tool_call_desc', index: 1, description: '列出产出目录' });
    expect(toolSegs()).toMatchObject([{ toolIndex: 1, command: '', description: '列出产出目录' }]);
    ev({ type: 'tool_call_delta', index: 1, content: 'ls ' });
    ev({ type: 'tool_call_delta', index: 1, content: 'outputs' });
    st().flushTokens();
    ev({ type: 'tool_call', index: 1, command: 'ls outputs', description: '列出产出目录' });
    expect(toolSegs()).toHaveLength(1);
    expect(toolSegs()[0]).toMatchObject({ command: 'ls outputs', description: '列出产出目录' });
  });

  it('written after the command: it lands on the streamed row', () => {
    useChatStore.setState({ messages: [msg('user', { content: 'q' })] });
    ev({ type: 'tool_call_delta', index: 2, content: 'python3 clean.py' });
    st().flushTokens();
    ev({ type: 'tool_call_desc', index: 2, description: '运行数据清洗脚本' });
    expect(toolSegs()).toHaveLength(1);
    expect(toolSegs()[0]).toMatchObject({ command: 'python3 clean.py', description: '运行数据清洗脚本' });
  });

  it('a final event without one keeps the streamed label, and older rows have none', () => {
    useChatStore.setState({ messages: [msg('user', { content: 'q' })] });
    ev({ type: 'tool_call_desc', index: 3, description: '查看日志' });
    ev({ type: 'tool_call', index: 3, command: 'tail log' });
    expect(toolSegs()[0].description).toBe('查看日志');
    ev({ type: 'tool_call', index: 4, command: 'ls' });
    expect(toolSegs()[1].description).toBeUndefined();
  });

  it('goes to its own row in a parallel round', () => {
    useChatStore.setState({ messages: [msg('user', { content: 'q' })] });
    ev({ type: 'tool_call_delta', index: 5, content: 'ls a' });
    ev({ type: 'tool_call_delta', index: 6, content: 'ls b' });
    st().flushTokens();
    ev({ type: 'tool_call_desc', index: 5, description: '看 a' });
    expect(toolSegs().map(s => s.description)).toEqual(['看 a', undefined]);
  });
});

describe('picked skills', () => {
  it('ride the user message and the run request, and a retry replays them', async () => {
    const bodies: Record<string, unknown>[] = [];
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url === '/api/DeepResearchAgent') {
        bodies.push(JSON.parse(String(init?.body)));
        return sseResponse(['data: {"type": "complete", "answer": "ok", "ok": true, "segments": [], "files_url": {}, "pics_url": []}\n\n', 'data: [DONE]\n\n']);
      }
      return new Response(JSON.stringify({ conversations: [] }));
    }));
    useChatStore.setState({ currentConversationId: 'c1', conversations: [] });
    st().setPendingSkills(['data-charts']);
    st().addUserMessage('画图');
    expect(st().messages[0].skills).toEqual(['data-charts']);
    await st().startStream('画图', [], 'deepseek-flash');
    expect(bodies[0].skills).toEqual(['data-charts']);
    expect(st().pendingSkills).toEqual([]);

    // A turn without picks sends none.
    st().addUserMessage('再来');
    await st().startStream('再来', [], 'deepseek-flash');
    expect(bodies[1].skills).toBeUndefined();

    // Retry of the first turn replays its skills from its user message.
    useChatStore.setState({ messages: [msg('user', { content: '画图', skills: ['data-charts'] }), msg('assistant', { error: 'x' })] });
    await st().retryLastTurn();
    expect(bodies[2]).toMatchObject({ skills: ['data-charts'], retry: true });
  });
});

describe('编辑 a user message', () => {
  const okRun = () => sseResponse(['data: {"type": "complete", "answer": "new", "ok": true, "segments": [], "files_url": {}, "pics_url": []}\n\n', 'data: [DONE]\n\n']);
  let bodies: Record<string, unknown>[];
  beforeEach(() => {
    bodies = [];
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url === '/api/DeepResearchAgent') {
        bodies.push(JSON.parse(String(init?.body)));
        return okRun();
      }
      return new Response(JSON.stringify({ conversations: [] }));
    }));
  });
  const q1 = msg('user', { content: 'q1', skills: ['data-charts'] });
  const a1 = msg('assistant', { content: 'a1' });
  const q2 = msg('user', { content: 'q2', filesUrl: { 'pic.png': '/api/upload-thumb/0123abcd_pic.png', 'a.pdf': '' } });
  const a2 = msg('assistant', { content: 'a2' });

  it('loads exactly that turn\'s text and skills, and 取消 restores the composer', () => {
    useChatStore.setState({ currentConversationId: 'c1', messages: [q1, a1, q2, a2],
                            composerText: 'my unsent draft', pendingSkills: ['research-report'] });
    st().startEdit(q2);
    expect(st().composerDraft).toBe('q2');
    expect(st().pendingSkills).toEqual([]);          // q2 had none: the picked one goes
    expect(st().composerEdit).toMatchObject({ replace: true, original: 'q2',
                                              keepFiles: q2.filesUrl, prev: { text: 'my unsent draft' } });
    st().startEdit(q1);                                // a second 编辑 keeps the first's restore point
    expect(st().composerEdit).toMatchObject({ replace: false, keepFiles: {}, prev: { text: 'my unsent draft' } });
    expect(st().pendingSkills).toEqual(['data-charts']);
    st().cancelEdit();
    expect(st().composerEdit).toBeNull();
    expect(st().composerDraft).toBe('my unsent draft');
    expect(st().pendingSkills).toEqual(['research-report']);
  });

  it('is refused while a turn runs', () => {
    useChatStore.setState({ messages: [q1, a1], isStreaming: true });
    st().startEdit(q1);
    expect(st().composerEdit).toBeNull();
    expect(st().composerDraft).toBeNull();
  });

  it('replaces the last turn: old Q/A gone locally, replace fields sent, history before it', async () => {
    useChatStore.setState({ currentConversationId: 'c1', conversations: [], messages: [q1, a1, q2, a2] });
    st().startEdit(q2);
    st().dropKeptFile('a.pdf');
    const edit = st().composerEdit!;
    st().endEdit();
    expect(st().replaceLastTurn('q2 edited', 'deepseek-flash', edit)).toBe(true);
    await vi.waitFor(() => expect(bodies.length).toBe(1));
    expect(bodies[0]).toMatchObject({ user_question: 'q2 edited', replace_question: 'q2', keep_files: ['pic.png'],
                                      history: [{ role: 'user', content: 'q1' }, { role: 'assistant', content: 'a1' }] });
    expect(bodies[0].retry).toBeUndefined();
    const users = st().messages.filter(m => m.role === 'user');
    expect(users.map(m => m.content)).toEqual(['q1', 'q2 edited']);
    expect(users[1].filesUrl).toEqual({ 'pic.png': '/api/upload-thumb/0123abcd_pic.png' });
  });

  it('a failed last turn is replaced-or-inserted (retry), and a retry replaces again', async () => {
    const failed = msg('assistant', { content: '', error: 'boom' });
    useChatStore.setState({ currentConversationId: 'c1', conversations: [], messages: [q1, a1, q2, failed] });
    st().startEdit(q2);
    expect(st().replaceLastTurn('q2 again', 'deepseek-flash', st().composerEdit!)).toBe(true);
    await vi.waitFor(() => expect(bodies.length).toBe(1));
    expect(bodies[0]).toMatchObject({ replace_question: 'q2', retry: true });
    useChatStore.setState(s => ({ isStreaming: false, messages: [...s.messages.slice(0, -1), msg('assistant', { error: 'x' })] }));
    await st().retryLastTurn();
    expect(bodies[1]).toMatchObject({ user_question: 'q2 again', replace_question: 'q2', retry: true });
  });

  it('an edit that is no longer about the last turn is not a replace', () => {
    useChatStore.setState({ currentConversationId: 'c1', messages: [q1, a1] });
    st().startEdit(q1);
    const edit = st().composerEdit!;
    useChatStore.setState({ messages: [q1, a1, q2, a2] });   // live sync brought a new turn in
    expect(st().replaceLastTurn('x', 'deepseek-flash', edit)).toBe(false);
    expect(st().messages).toHaveLength(4);
  });
});

describe('composer drafts', () => {
  const user = (id: string) => ({ id, username: id, created_at: '' });
  const file = (name: string) => new File(['x'], name);
  let stored: Map<string, string>;

  const fakeStorage = (over: Partial<Storage> = {}) => ({
    get length() { return stored.size; },
    key: (i: number) => [...stored.keys()][i] ?? null,
    getItem: (k: string) => stored.get(k) ?? null,
    setItem: (k: string, v: string) => { stored.set(k, v); },
    removeItem: (k: string) => { stored.delete(k); },
    ...over,
  });

  /** Conversations load empty; `create` answers the draft's POST /conversations. */
  const stubApi = (create: () => Response | Promise<Response> = () => new Response('', { status: 500 })) =>
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url === '/api/conversations' && init?.method === 'POST') return create();
      if (url === '/api/DeepResearchAgent') {
        return sseResponse(['data: {"type": "complete", "answer": "ok", "ok": true, "segments": [], "files_url": {}, "pics_url": []}\n\n', 'data: [DONE]\n\n']);
      }
      // The list always has the open one: a missing row means deleted elsewhere.
      const open = st().currentConversationId;
      return new Response(JSON.stringify({ messages: [], conversations: open ? [{ id: open, title: '' }] : [] }));
    }));

  /** A page reload: the store starts over, the storage stays. */
  const reload = (id = 'u1') => {
    flushDrafts();
    useChatStore.setState(initial, true);
    useChatStore.setState({ currentUser: user(id) });
  };

  const sendFromDraft = async (question: string) => {
    st().setComposerText('');
    st().addUserMessage(question);
    await st().startStream(question, [], 'm');
  };

  beforeEach(() => {
    stored = new Map();
    vi.stubGlobal('localStorage', fakeStorage());
    stubApi();
    useChatStore.setState({ currentUser: user('u1') });
  });

  afterEach(() => {
    flushDrafts();
  });

  it('each conversation keeps its own text, skills and files', async () => {
    await st().switchConversation('a');
    st().setComposerText('写给 A');
    st().setPendingSkills(['charts']);
    const f = file('a.csv');
    st().setPendingFiles([f]);

    await st().switchConversation('b');
    expect(st().composerText).toBe('');
    expect(st().pendingSkills).toEqual([]);
    expect(st().pendingFiles).toEqual([]);
    st().setComposerText('写给 B');

    await st().switchConversation('a');
    expect(st().composerText).toBe('写给 A');
    expect(st().pendingSkills).toEqual(['charts']);
    expect(st().pendingFiles).toEqual([f]);

    st().enterDraft();
    expect(st().composerText).toBe('');
    expect(st().pendingFiles).toEqual([]);
    await st().switchConversation('b');
    expect(st().composerText).toBe('写给 B');
  });

  it('a forced reload of the open conversation leaves the composer alone', async () => {
    await st().switchConversation('a');
    st().setComposerText('还在写');
    const f = file('a.csv');
    st().setPendingFiles([f]);
    await st().switchConversation('a', { force: true });
    expect(st().composerText).toBe('还在写');
    expect(st().pendingFiles).toEqual([f]);
  });

  it('text and skills survive a page reload, files do not', async () => {
    await st().switchConversation('a');
    st().setComposerText('刷新前');
    st().setPendingSkills(['charts']);
    st().setPendingFiles([file('a.csv')]);

    reload();
    await st().switchConversation('a');
    expect(st().composerText).toBe('刷新前');
    expect(st().pendingSkills).toEqual(['charts']);
    expect(st().pendingFiles).toEqual([]);
  });

  it('a user arriving does not replace what was already typed', async () => {
    st().setComposerText('新对话草稿');
    flushDrafts();
    useChatStore.setState(initial, true);
    useChatStore.setState({ composerText: '先打的字' });
    useChatStore.setState({ currentUser: user('u1') });
    expect(st().composerText).toBe('先打的字');
  });

  it('a user arriving with an empty composer gets the draft of the open conversation', () => {
    useChatStore.setState({ currentConversationId: 'a' });
    st().setComposerText('A 的草稿');
    flushDrafts();
    useChatStore.setState({ ...initial, currentConversationId: 'a' }, true);
    useChatStore.setState({ currentUser: user('u1') });
    expect(st().composerText).toBe('A 的草稿');
  });

  it('never shows one account the drafts of another', async () => {
    st().setComposerText('u1 的草稿');
    reload('u2');
    expect(st().composerText).toBe('');
  });

  it('an expired session keeps the drafts; signing out removes them', () => {
    st().setComposerText('草稿');
    st().setPendingFiles([file('a.csv')]);
    st().logout();
    expect(st().composerText).toBe('');
    expect(st().pendingFiles).toEqual([]);
    useChatStore.setState({ currentUser: user('u1') });
    expect(st().composerText).toBe('草稿');

    st().logout({ clearDrafts: true });
    expect([...stored.keys()].filter(k => k.startsWith('dra-composer-draft:'))).toEqual([]);
    useChatStore.setState({ currentUser: user('u1') });
    expect(st().composerText).toBe('');
  });

  it("signing out removes only that user's drafts", () => {
    st().setComposerText('u1 的草稿');
    reload('u2');
    st().setComposerText('u2 的草稿');
    st().logout({ clearDrafts: true });
    useChatStore.setState({ currentUser: user('u1') });
    expect(st().composerText).toBe('u1 的草稿');
  });

  it('a new chat has its own draft per project', () => {
    st().setComposerText('普通新对话');
    st().enterDraft('p1');
    expect(st().composerText).toBe('');
    st().setComposerText('项目里的新对话');
    st().enterDraft();
    expect(st().composerText).toBe('普通新对话');
    st().enterDraft('p1');
    expect(st().composerText).toBe('项目里的新对话');
  });

  it('sending clears the saved draft of an existing conversation', async () => {
    await st().switchConversation('a');
    st().setComposerText('问题');
    st().setPendingSkills(['charts']);
    st().setComposerText('');
    st().addUserMessage('问题');
    await st().startStream('问题', [], 'm');
    reload();
    await st().switchConversation('a');
    expect(st().composerText).toBe('');
    expect(st().pendingSkills).toEqual([]);
  });

  it('a draft whose conversation could not be created keeps its question', async () => {
    st().setPendingSkills(['charts']);
    await sendFromDraft('要保住的问题');
    expect(last().error).toContain('新建对话失败');
    // The failed turn shows it with a retry; the composer stays free.
    expect(st().composerText).toBe('');

    // Leaving, or reloading, brings it back.
    st().enterDraft();
    expect(st().composerText).toBe('要保住的问题');
    expect(st().pendingSkills).toEqual(['charts']);
    expect(st().messages).toEqual([]);
    reload();
    expect(st().composerText).toBe('要保住的问题');
  });

  it('adopting a draft drops the saved question and moves what was typed meanwhile', async () => {
    let answer!: (r: Response) => void;
    stubApi(() => new Promise<Response>(r => { answer = r; }));
    const sent = sendFromDraft('第一个问题');
    await vi.waitFor(() => expect(answer).toBeDefined());
    st().setComposerText('下一个问题');
    answer(new Response(JSON.stringify({ conversation: { id: 'c9', title: '' } })));
    await sent;
    expect(st().currentConversationId).toBe('c9');
    expect(st().composerText).toBe('下一个问题');

    reload();
    expect(st().composerText).toBe('');
    await st().switchConversation('c9');
    expect(st().composerText).toBe('下一个问题');
  });

  it('a retry that succeeds drops the question the failed send held', async () => {
    await sendFromDraft('重试的问题');
    expect(last().error).toBeTruthy();
    stubApi(() => new Response(JSON.stringify({ conversation: { id: 'c9', title: '' } })));
    await st().retryLastTurn();
    expect(st().currentConversationId).toBe('c9');
    reload();
    expect(st().composerText).toBe('');
  });

  it('deleting a conversation deletes its draft and files', async () => {
    await st().switchConversation('a');
    st().setComposerText('A 的草稿');
    st().setPendingFiles([file('a.csv')]);
    await st().switchConversation('b');
    st().setComposerText('B 的草稿');
    st().setPendingFiles([file('b.csv')]);

    await st().deleteConversation('a');
    expect(st().stashedFiles).toEqual({});
    expect(st().composerText).toBe('B 的草稿');

    await st().deleteConversation('b');
    expect(st().currentConversationId).toBeNull();
    expect(st().composerText).toBe('');
    expect(st().pendingFiles).toEqual([]);
    await st().switchConversation('a');
    expect(st().composerText).toBe('');
  });

  it('keeps only the most recent drafts of a user', async () => {
    vi.useFakeTimers();
    try {
      for (let i = 0; i < 52; i++) {
        vi.setSystemTime(1000 + i);
        useChatStore.setState({ currentConversationId: `c${i}` });
        st().setComposerText(`草稿 ${i}`);
        flushDrafts();
      }
    } finally {
      vi.useRealTimers();
    }
    expect([...stored.keys()].length).toBe(50);
    expect(stored.has('dra-composer-draft:u1:c0')).toBe(false);
    expect(stored.has('dra-composer-draft:u1:c51')).toBe(true);
  });

  it('a draft localStorage refuses is still kept for this tab', async () => {
    vi.stubGlobal('localStorage', fakeStorage({
      setItem: () => { throw new DOMException('full', 'QuotaExceededError'); },
    }));
    await st().switchConversation('a');
    st().setComposerText('存不进去');
    await st().switchConversation('b');
    expect(st().composerText).toBe('');
    await st().switchConversation('a');
    expect(st().composerText).toBe('存不进去');
    st().setComposerText('');
    flushDrafts();
  });

  it('a corrupt entry reads as empty', async () => {
    stored.set('dra-composer-draft:u1:a', '{not json');
    await st().switchConversation('a');
    expect(st().composerText).toBe('');
    expect(st().pendingSkills).toEqual([]);
  });

  it('messages the agent never read join what is being typed', () => {
    useChatStore.setState({ composerText: '正在写', pendingSteers: [{ id: 's1', text: '没送达' }] });
    st().restoreUnappliedSteers();
    expect(st().composerText).toBe('正在写\n\n没送达');
  });
});

describe('model round retries', () => {
  const streaming = (segments: Message['segments'] = [], content = '') => useChatStore.setState({
    isStreaming: true,
    messages: [msg('user'), msg('assistant', { isStreaming: true, segments, content })],
  });
  const retry = (extra: Record<string, unknown> = {}) =>
    ev({ type: 'model_retry', attempt: 1, delay: 5, reason: 'connection', ...extra });

  const lastSeg = () => last().segments[last().segments.length - 1];

  beforeEach(() => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ conversations: [] }))));
  });

  it("takes back the round's output and shows the wait", () => {
    streaming();
    ev({ type: 'round_begin' });
    ev({ type: 'thinking', content: '半截思考' });
    ev({ type: 'text', content: '半截回答' });
    ev({ type: 'tool_call_delta', index: 1, content: 'rm -rf' });
    retry({ attempt: 2, reason: 'rate_limit' });

    expect(last().segments).toEqual([]);
    expect(last().content).toBe('');
    expect(last().isStreaming).toBe(true);
    expect(st().modelRetry?.attempt).toBe(2);
    expect(st().modelRetry?.reason).toBe('rate_limit');
    expect(st().modelRetry!.retryAt - Date.now() / 1000).toBeCloseTo(5, 0);
    expect(st().isStreaming).toBe(true);
  });

  it('keeps earlier rounds, even when the failed one merged into their last segment', () => {
    streaming();
    ev({ type: 'round_begin' });
    ev({ type: 'text', content: '第一轮说明' });
    ev({ type: 'tool_call', index: 1, command: 'ls' });
    ev({ type: 'tool_resp', index: 1, response: 'ok', exit_code: 0 });
    ev({ type: 'text', content: '第二轮说明' });
    ev({ type: 'round_begin' });
    ev({ type: 'text', content: '接着写的半截' });
    expect(lastSeg().content).toBe('第二轮说明接着写的半截');

    retry();
    expect(last().segments.map(s => s.type)).toEqual(['answer', 'tool_call', 'tool_resp', 'answer']);
    expect(lastSeg().content).toBe('第二轮说明');
    expect(last().content).toBe('第一轮说明第二轮说明');
  });

  it('a retry after a retry goes back to the same place, and the new attempt streams normally', () => {
    streaming();
    ev({ type: 'text', content: '之前' });
    ev({ type: 'round_begin' });
    ev({ type: 'text', content: '第一次' });
    retry();
    ev({ type: 'round_begin' });
    ev({ type: 'text', content: '第二次' });
    retry({ attempt: 2 });
    ev({ type: 'round_begin' });
    expect(last().content).toBe('之前');
    expect(st().modelRetry?.attempt).toBe(2);

    ev({ type: 'text', content: '成功' });
    expect(last().content).toBe('之前成功');
    expect(st().modelRetry).toBeNull();
  });

  it.each([
    ['thinking', { type: 'thinking', content: 'x' }],
    ['tool_call', { type: 'tool_call', index: 1, command: 'ls' }],
    ['tool_call_delta', { type: 'tool_call_delta', index: 1, content: 'l' }],
  ])('%s clears the notice', (_name, event) => {
    streaming();
    ev({ type: 'round_begin' });
    retry();
    ev(event);
    expect(st().modelRetry).toBeNull();
  });

  it('other events leave the notice up', () => {
    streaming();
    ev({ type: 'round_begin' });
    retry();
    ev({ type: 'context_usage', used: 1, window: 10 });
    expect(st().modelRetry).not.toBeNull();
  });

  it('is gone with the turn, however it ends', () => {
    streaming();
    ev({ type: 'round_begin' });
    retry();
    ev({ type: 'error', message: '失败' });
    expect(st().modelRetry).toBeNull();
    expect(st().roundCheckpoint).toBeNull();

    streaming();
    ev({ type: 'round_begin' });
    retry();
    ev({ type: 'complete', answer: 'A', segments: [], files_url: {}, pics_url: [], ok: true });
    expect(st().modelRetry).toBeNull();

    streaming();
    ev({ type: 'round_begin' });
    retry();
    st().stopStream();
    expect(st().modelRetry).toBeNull();
  });

  it('a replay of the same events lands on the same state', () => {
    const events = [
      { type: 'round_begin' },
      { type: 'text', content: '第一轮' },
      { type: 'tool_call', index: 1, command: 'ls' },
      { type: 'tool_resp', index: 1, response: 'ok', exit_code: 0 },
      { type: 'round_begin' },
      { type: 'text', content: '半截' },
      { type: 'model_retry', attempt: 1, delay: 2, reason: 'stream_cut' },
      { type: 'round_begin' },
      { type: 'text', content: '完整' },
    ];
    const fold = () => {
      streaming();
      events.forEach(ev);
      return { content: last().content, types: last().segments.map(s => [s.type, s.content]) };
    };
    const first = fold();
    expect(first.content).toBe('第一轮完整');
    expect(fold()).toEqual(first);
  });

  it('with no checkpoint it leaves the message alone', () => {
    streaming([{ type: 'answer', content: '已有', startTime: 1 }], '已有');
    retry();
    expect(last().content).toBe('已有');
    expect(st().modelRetry).not.toBeNull();
  });
});

describe('workspace saved after the answer', () => {
  beforeEach(() => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ conversations: [] }))));
  });

  it('complete with workspace_saving marks the conversation until its save is over', () => {
    useChatStore.setState({
      currentConversationId: 'c1', isStreaming: true,
      messages: [msg('user'), msg('assistant', { isStreaming: true })],
    });
    ev({ type: 'complete', answer: 'A', ok: true, segments: [], files_url: { 'outputs/r.md': 'u' },
         pics_url: [], workspace_saving: true });
    // The cards come with the answer — not after the save.
    expect(last()).toMatchObject({ isStreaming: false, filesUrl: { 'outputs/r.md': 'u' } });
    expect(st().workspaceSaving).toBe('c1');
  });

  it('complete without a save clears an older mark', () => {
    useChatStore.setState({
      currentConversationId: 'c1', isStreaming: true, workspaceSaving: 'c1',
      messages: [msg('assistant', { isStreaming: true })],
    });
    ev({ type: 'complete', answer: 'A', ok: false, segments: [], files_url: {}, pics_url: [] });
    expect(st().workspaceSaving).toBeNull();
  });

  it('workspace_wait shows until the turn gets going', () => {
    useChatStore.setState({ isStreaming: true, messages: [msg('user'), msg('assistant', { isStreaming: true })] });
    ev({ type: 'workspace_wait' });
    expect(st().workspaceWait).toBe(true);
    ev({ type: 'round_begin' });
    expect(st().workspaceWait).toBe(false);
    ev({ type: 'workspace_wait' });
    ev({ type: 'workspace_wait', done: true });   // the wait ended before any round
    expect(st().workspaceWait).toBe(false);
  });

  it('workspace_update keeps the listing cap so the panel can say so', () => {
    useChatStore.setState({ isStreaming: true, messages: [msg('user'), msg('assistant', { isStreaming: true })] });
    ev({ type: 'workspace_update', files: { 'a.md': [2, 1] }, files_truncated: true, files_total: 9000, files_size: 123456 });
    expect(st().workspace).toMatchObject({ files: { 'a.md': [2, 1] }, files_truncated: true, files_total: 9000, files_size: 123456 });
    ev({ type: 'workspace_update', files: { 'b.md': [3, 1] } });
    expect(st().workspace?.files_truncated).toBeFalsy();
  });
});

describe('message times', () => {
  afterEach(() => { vi.unstubAllGlobals(); });

  it('a question is stamped when sent, an answer when its turn completes', () => {
    useChatStore.setState({ messages: [], pendingFiles: [], pendingSkills: [] });
    const before = Date.now();
    st().addUserMessage('问题');
    expect(last().createdAt).toBeGreaterThanOrEqual(before);

    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ conversations: [] }))));
    useChatStore.setState({ isStreaming: true, messages: [...st().messages, msg('assistant', { isStreaming: true })] });
    expect(last().createdAt).toBeUndefined();  // still running: no time yet
    ev({ type: 'complete', answer: 'A', ok: true, segments: [], files_url: {}, pics_url: [] });
    expect(last().createdAt).toBeGreaterThanOrEqual(before);
  });

  it('a failed turn gets its time too', () => {
    useChatStore.setState({ isStreaming: true, messages: [msg('user')] });
    st().setError('boom');
    expect(last()).toMatchObject({ role: 'assistant', error: 'boom' });
    expect(last().createdAt).toEqual(expect.any(Number));
  });

  it('a loaded conversation carries messages.created_at', async () => {
    const store = new Map<string, string>();
    vi.stubGlobal('localStorage', {
      getItem: (k: string) => store.get(k) ?? null, setItem: (k: string, v: string) => { store.set(k, v); },
      removeItem: (k: string) => { store.delete(k); },
    });
    vi.stubGlobal('fetch', vi.fn(async (url: string) => new Response(JSON.stringify(
      String(url).startsWith('/api/conversations/t1')
        ? { id: 't1', title: 't', messages: [
            { role: 'user', content: 'Q', created_at: '2026-11-09T06:06:26.138607+00:00' },
            { role: 'assistant', content: 'A', processing_time: 39.9, created_at: '2026-11-09T06:07:06.038753+00:00' },
            { role: 'assistant', content: 'old row' },
          ] }
        : { conversations: [] }))));
    await st().switchConversation('t1');
    expect(st().messages.map(m => m.createdAt)).toEqual([
      Date.UTC(2026, 10, 9, 6, 6, 26, 138), Date.UTC(2026, 10, 9, 6, 7, 6, 38), undefined,
    ]);
  });
});

describe('sub-agent traces', () => {
  const tev = (agent: string, seq: number, kind: string, extra: Record<string, unknown> = {}) =>
    ({ agent, seq, kind, ts: 100 + seq, ...extra });

  it('live events land beside the transcript, deduplicated, and map the row to its trace', () => {
    const m = msg('assistant', { isStreaming: true });
    useChatStore.setState({ messages: [m] });
    ev({ type: 'subagent_trace', trace_id: 't1', tool_index: 3, events: [tev('a', 0, 'start', { name: 'mkt' })] });
    // a re-attach replays; the final read of the trace file repeats what the tail sent
    ev({ type: 'subagent_trace', trace_id: 't1', tool_index: 3,
         events: [tev('a', 0, 'start', { name: 'mkt' }), tev('a', 1, 'tool', { call: 'c', command: 'ls' })] });
    expect(st().subagentTraces.t1.events.map(e => e.seq)).toEqual([0, 1]);
    expect(st().subagentTraces.t1.status).toBe('live');
    expect(st().traceByTool[`${m.id}:3`]).toBe('t1');
    // not in the segments: a model retry restores an older segment list
    expect(last().segments).toEqual([]);
  });

  it('survives the end of the turn (the panel keeps the trace without a fetch)', () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('[]', { status: 200 })));
    useChatStore.setState({ messages: [msg('assistant', { isStreaming: true })] });
    ev({ type: 'subagent_trace', trace_id: 't1', tool_index: 1, events: [tev('a', 0, 'start')] });
    ev({ type: 'complete', answer: 'ok', segments: [], files_url: {}, pics_url: [], search_count: 1,
         processing_time: 1, ok: true });
    expect(st().subagentTraces.t1.events).toHaveLength(1);
  });

  it('a stored trace is fetched once, and a 404 says so', async () => {
    useChatStore.setState({ currentConversationId: 'c1' });
    const fetchMock = vi.fn(async (_url: string) => new Response(JSON.stringify({
      id: 't9', tool_index: 2, events: [tev('a', 0, 'start'), tev('a', 0, 'start')] }), { status: 200 }));
    vi.stubGlobal('fetch', fetchMock);
    await st().loadSubagentTrace('t9', 2);
    await st().loadSubagentTrace('t9', 2);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0][0]).toBe('/api/conversations/c1/subagent-traces/t9');
    expect(st().subagentTraces.t9).toMatchObject({ status: 'loaded', toolIndex: 2 });
    expect(st().subagentTraces.t9.events).toHaveLength(1);

    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 404 })));
    await st().loadSubagentTrace('gone', 1);
    expect(st().subagentTraces.gone.status).toBe('error');
    expect(st().subagentTraces.gone.error).toContain('没有找到');
  });

  it('background agents remember which tool call shows their steps', () => {
    useChatStore.setState({ messages: [msg('assistant', { isStreaming: true })] });
    ev({ type: 'bg_agent', name: 'mkt', status: 'running', started_at: 100, finished_at: null,
         tool_calls: 0, runs: 1, tool_index: 4 });
    expect(st().bgAgents.mkt.toolIndex).toBe(4);
    ev({ type: 'bg_agent_notice', name: 'mkt', status: 'done', tool_calls: 3, elapsed: 9, work_dir: '/w',
         runs: 1, tool_index: 4 });
    expect(JSON.parse(last().segments[0].content).tool_index).toBe(4);
  });
});

describe('tool panel: following and sub-agent focus', () => {
  const streaming = () => {
    const m = msg('assistant', { isStreaming: true, segments: [
      { type: 'tool_call', content: 'echo one', toolIndex: 1, startTime: 1 },
      { type: 'tool_resp', content: '{}', toolIndex: 1, startTime: 2 },
      { type: 'tool_call', content: 'sleep 45', toolIndex: 2, startTime: 3 },
    ] });
    useChatStore.setState({ messages: [m], isStreaming: true });
    return m;
  };

  it('a click on an older step ends following — in the same update as the selection', () => {
    const m = streaming();
    st().openToolDetail(m.id, 2);
    expect(st().toolDetailFollow).toBe(true);           // the running newest step: watch the run
    st().openToolDetail(m.id, 1);
    expect(st().toolDetail).toEqual({ messageId: m.id, toolIndex: 1 });
    expect(st().toolDetailFollow).toBe(false);          // inspecting: nothing may snap it back
  });

  it('follow-mode advances keep following; the switch turns it off', () => {
    const m = streaming();
    st().openToolDetail(m.id, 1, 'follow');
    expect(st().toolDetailFollow).toBe(true);
    st().setToolDetailFollow(false);
    expect(st().toolDetailFollow).toBe(false);
  });

  it('a finished turn never follows', () => {
    const m = msg('assistant', { segments: [{ type: 'tool_call', content: 'ls', toolIndex: 1, startTime: 1 }] });
    useChatStore.setState({ messages: [m] });
    st().openToolDetail(m.id, 1);
    expect(st().toolDetailFollow).toBe(false);
  });

  it('naming a sub-agent focuses it, inspects (no following), and a repeat click counts again', () => {
    const m = streaming();
    st().openToolDetail(m.id, 2, 'user', { agent: 'beta1' });
    const f1 = st().subagentFocus!;
    expect(f1).toMatchObject({ messageId: m.id, toolIndex: 2, agent: 'beta1' });
    expect(st().toolDetailFollow).toBe(false);
    st().openToolDetail(m.id, 2, 'user', { agent: 'beta1' });
    expect(st().subagentFocus!.n).toBeGreaterThan(f1.n);
    st().openToolDetail(m.id, 1);                        // a plain click clears it
    expect(st().subagentFocus).toBeNull();
    st().openToolDetail(m.id, 2, 'user', { name: 'scout' });
    expect(st().subagentFocus).toMatchObject({ name: 'scout' });
    st().closeToolDetail();
    expect(st().subagentFocus).toBeNull();
    expect(st().toolDetailFollow).toBe(false);
  });
});

describe('the transcript follows what the user sends', () => {
  it('a sent question bumps followLatestTick, before the first await', async () => {
    vi.stubGlobal('fetch', vi.fn(async (url: string) => (url === '/api/DeepResearchAgent'
      ? sseResponse(['data: {"type": "complete", "answer": "ok", "ok": true, "segments": [], "files_url": {}, "pics_url": []}\n\n', 'data: [DONE]\n\n'])
      : new Response(JSON.stringify({ conversations: [] })))));
    useChatStore.setState({ currentConversationId: 'c1', messages: [msg('user', { content: 'q' })], followLatestTick: 4 });
    const p = st().startStream('q', [], 'm');
    // Set synchronously with the placeholder: the view jumps as the question appears.
    expect(st().followLatestTick).toBe(5);
    await p;
  });

  it('an accepted mid-run message bumps it too; a refused one does not', async () => {
    useChatStore.setState({ currentConversationId: 'c1', isStreaming: true, messages: [], pendingSteers: [], followLatestTick: 0 });
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ ok: true, id: 's1' }))));
    expect(await st().sendSteer('补充一句')).toBe(true);
    expect(st().followLatestTick).toBe(1);
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 409 })));
    expect(await st().sendSteer('再补充')).toBe(false);
    expect(st().followLatestTick).toBe(1);
  });
});

describe('where the sandbox runs (model-info)', () => {
  it('keeps the backend and, on docker only, the workspace root', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify(
      { default_model: 'm', models: [], sandbox_backend: 'docker', workspace_root: '/w' }))));
    await st().loadModelInfo();
    expect(st()).toMatchObject({ sandboxBackend: 'docker', workspaceRoot: '/w' });
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify(
      { default_model: 'm', models: [], workspace_root: '/leak' }))));
    await st().loadModelInfo();
    // An older backend (no field) means e2b, and then no path is kept.
    expect(st()).toMatchObject({ sandboxBackend: 'e2b', workspaceRoot: null });
  });

  it('keeps the folder opener on docker only, and only a known one', async () => {
    const load = async (body: object) => {
      vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ default_model: 'm', models: [], ...body }))));
      await st().loadModelInfo();
      return st().workspaceOpener;
    };
    expect(await load({ sandbox_backend: 'docker', workspace_opener: 'finder' })).toBe('finder');
    expect(await load({ sandbox_backend: 'docker', workspace_opener: null })).toBeNull();
    expect(await load({ sandbox_backend: 'docker', workspace_opener: 'rm -rf' })).toBeNull();
    expect(await load({ sandbox_backend: 'e2b', workspace_opener: 'finder' })).toBeNull();
  });
});

describe('the auto-opened tool panel gives way to the answer', () => {
  const start = (auto: boolean, onThisTurn = true) => {
    useChatStore.setState({
      isStreaming: true, currentConversationId: null,
      messages: [msg('user', { content: 'q' }), msg('assistant', { id: 'a1', isStreaming: true })],
      toolDetail: { messageId: onThisTurn ? 'a1' : 'old', toolIndex: 2 }, toolDetailAuto: auto, toolDetailFollow: auto,
      autoOpenToolDetail: true,
    });
  };
  const done = (ok = true) => ev({ type: 'complete', answer: 'A', segments: [], files_url: {}, pics_url: [], ok, ...(ok ? {} : { error: 'x' }) });

  it('closes when the turn completes, without opting out of auto-open', () => {
    start(true);
    done();
    expect(st()).toMatchObject({ toolDetail: null, toolDetailAuto: false, autoOpenToolDetail: true });
  });

  it('stays when the user opened it, or it shows another turn, or the turn failed', () => {
    start(false); done();
    expect(st().toolDetail).toEqual({ messageId: 'a1', toolIndex: 2 });
    start(true, false); done();
    expect(st().toolDetail).toEqual({ messageId: 'old', toolIndex: 2 });
    start(true); done(false);
    expect(st().toolDetail).toEqual({ messageId: 'a1', toolIndex: 2 });
  });
});
