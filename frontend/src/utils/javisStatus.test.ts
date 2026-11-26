import { describe, expect, it } from 'vitest';
import { deriveJavisState, faviconSvg } from '../components/javis/JavisMark';
import type { JavisSummary, JavisTask, JavisWaiting } from '../store/javisStore';
import { cnCount, miniTasks, selectModelMissing, statusLine, taskMinutes } from './javisStatus';

const sum = (x: Partial<JavisSummary> = {}) => ({
  tasks_running: 0, tasks_queued: 0, tasks_unseen: 0, watches_active: 0, watches_paused: 0,
  followups: 0, next_followup: null, ...x,
});

describe('javis status sentence', () => {
  it('says what is in hand, in words', () => {
    expect(statusLine({ summary: sum({ tasks_running: 1, tasks_queued: 1, tasks_unseen: 1 }) }))      .toBe('Javis 在线。两件事在办，一件事等你看。');
    expect(statusLine({ summary: sum({ tasks_unseen: 3 }) })).toBe('Javis 在线。三件事等你看。');
    expect(statusLine({ summary: sum() })).toBe('Javis 在线。一切就绪，随时吩咐。');
  });
  it('counts', () => {
    expect([1, 2, 10, 11].map(cnCount)).toEqual(['一', '两', '十', '11']);
  });
});

describe('status bar line', () => {
  it('says who is busy once: the main line in the head, tasks in the tail', () => {
    // A running task alone: the main line is online, not "working".
    expect(statusLine({ summary: sum({ tasks_running: 1, tasks_unseen: 2 }) }))
      .toBe('Javis 在线。一件事在办，两件事等你看。');
    expect(statusLine({ summary: sum({ tasks_running: 1 }), mainlineRunning: true }))
      .toBe('Javis 正在处理你的消息。一件事在办。');
    expect(statusLine({ summary: sum(), mainlineRunning: true })).toBe('Javis 正在处理你的消息。');
    expect(statusLine({ summary: sum(), unread: 2, mainlineRunning: true })).toBe('Javis 有两条新通知。');
    expect(statusLine({ summary: sum({ tasks_running: 1 }), offline: true, unread: 1 }))
      .toBe('Javis 离线，正在重连。一件事在办。');
    expect(statusLine({ summary: null })).toBe('Javis 在线。一切就绪，随时吩咐。');
  });

  it('never says "all ready" with no model to answer with (a new install)', () => {
    expect(statusLine({ summary: sum(), modelMissing: true }))
      .toBe('Javis 还没接上模型。在 .env 里配好模型后重启后端。');
    expect(statusLine({ summary: sum(), modelMissing: true, headOnly: true })).toBe('Javis 还没接上模型。');
    // Offline says nothing about the model: the page cannot know it then.
    expect(statusLine({ summary: sum(), modelMissing: true, offline: true })).toBe('Javis 离线，正在重连。');
    const info = (configured?: boolean) => ({ selectedModel: 'm', models: [
      { name: 'm', reasoning_efforts: [], default_reasoning_effort: null, configured }] });
    expect(selectModelMissing(info(false))).toBe(true);
    expect(selectModelMissing(info(true))).toBe(false);
    expect(selectModelMissing(info(undefined))).toBe(false);   // an older backend
    expect(selectModelMissing({ selectedModel: '', models: [] })).toBe(false);   // not loaded yet
  });
});

describe('what waits on the owner', () => {
  const ask = (x: Partial<JavisWaiting> = {}): JavisWaiting => ({
    conversation_id: 'c', task_id: 't1', kind: 'question', title: '登录检查', prompt: '哪个账号？', ...x });
  it('comes before notices and work, and is not counted as work under way', () => {
    expect(statusLine({ summary: sum({ tasks_running: 2, waiting: [ask()] }), unread: 1 }))
      .toBe('任务「登录检查」在等你回答。一件事在办。');
    expect(statusLine({ summary: sum({ tasks_running: 1, waiting: [ask({ kind: 'desktop' })] }) }))
      .toBe('任务「登录检查」要你在桌面上操作。');
    expect(statusLine({ summary: sum({ waiting: [ask({ task_id: null })] }), mainlineRunning: true }))
      .toBe('Javis 在等你回答。');
    expect(statusLine({ summary: sum({ tasks_running: 1, waiting: [ask(), ask({ task_id: null })] }) }))
      .toBe('两件事在等你回应。');
    expect(statusLine({ summary: sum({ tasks_running: 1, waiting: [ask()] }), offline: true }))
      .toBe('Javis 离线，正在重连。一件事在办。');
  });
  it('turns the light amber even when every notice is read', () => {
    const s = { online: true, unread: 0, waiting: 0, mainlineRunning: true, tasksRunning: 1 };
    expect(deriveJavisState(s)).toBe('working');
    expect(deriveJavisState({ ...s, waiting: 1 })).toBe('alert');
    expect(deriveJavisState({ ...s, waiting: 1, online: false })).toBe('offline');
  });
  it('a result waiting unopened is a second light, off when offline', () => {
    expect(faviconSvg('working', true)).toContain('data-ready');
    expect(faviconSvg('working')).not.toContain('data-ready');
    expect(faviconSvg('offline', true)).not.toContain('data-ready');
  });
});

const task = (id: string, x: Partial<JavisTask> = {}): JavisTask => ({
  id, title: `t${id}`, status: 'done', conversation_id: `c${id}`, full_access: true,
  created_at: '', started_at: null, finished_at: null, seen: true, summary: '', error: null, files: [], ...x,
});

describe('the mini window', () => {
  it('lists what waits on the owner first, then results, then work', () => {
    const tasks = [
      task('run', { status: 'running' }), task('q', { status: 'queued' }), task('seen'),
      task('ask', { status: 'running', waiting: '哪个账号？' }), task('res', { seen: false }),
    ];
    expect(miniTasks(tasks).shown.map(t => t.id)).toEqual(['ask', 'res', 'run']);
    expect(miniTasks(tasks).more).toBe(1);
    expect(miniTasks([])).toEqual({ shown: [], more: 0 });
    expect(tasks[0].id).toBe('run');   // the store's array is not sorted in place
  });
  it('drops the tail the rows already say', () => {
    expect(statusLine({ summary: sum({ tasks_running: 1, tasks_unseen: 1 }), headOnly: true })).toBe('Javis 在线。');
  });
  it('counts the minutes, whatever the clock', () => {
    const at = (iso: string | null) => taskMinutes(task('x', { started_at: iso }), Date.parse('2026-11-23T12:00:00Z'));
    expect([at('2026-11-23T11:59:30Z'), at('2026-11-23T11:43:00Z'), at('2026-11-23T10:55:00Z')])
      .toEqual(['刚开始', '17 分钟', '1 小时 5 分']);
    expect([at('2026-11-23T12:00:20Z'), at(null), at('bad')]).toEqual(['刚开始', '', '']);
  });
});
