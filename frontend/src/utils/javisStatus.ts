/**
 * Javis's status in one sentence (javis.md §P3.16, §P3.18), from the real
 * counts of GET /javis/status → summary: the home band and the mini window.
 */
import type { JavisSummary, JavisTask, JavisWaiting } from '../store/javisStore';
import type { ModelInfo } from '../types';

const CN = ['零', '一', '两', '三', '四', '五', '六', '七', '八', '九', '十'];

/** 1..10 in words (两, not 二, before a measure word); digits beyond. */
export function cnCount(n: number): string {
  return n >= 0 && n <= 10 ? CN[n] : String(n);
}

function waitingHead(asks: JavisWaiting[]): string {
  if (asks.length > 1) return `${cnCount(asks.length)}件事在等你回应`;
  const w = asks[0];
  if (!w.task_id) return 'Javis 在等你回答';
  return `任务「${w.title}」${w.kind === 'desktop' ? '要你在桌面上操作' : '在等你回答'}`;
}

/** The model a send would use has no endpoint or key (a new install with an
    unfilled .env). False until /model-info has answered. */
export function selectModelMissing(s: { models: ModelInfo[]; selectedModel: string }): boolean {
  return s.models.find(m => m.name === s.selectedModel)?.configured === false;
}

/** The status bar's sentence (javis.md §P3.18): who is busy, said once. The
    head is the main line itself (offline > no model > something waits on you
    > new notices > answering you > online); the tail is the tasks, so a
    running task never reads as "the main line is working". */
export function statusLine(x: {
  summary: JavisSummary | null; offline?: boolean; unread?: number; mainlineRunning?: boolean;
  /** No model to answer with: never "all ready" (selectModelMissing). */
  modelMissing?: boolean;
  /** Only the head: the tasks are listed right below (the mini window). */
  headOnly?: boolean;
}): string {
  const s = x.summary;
  const asks = s?.waiting ?? [];
  const head = x.offline ? 'Javis 离线，正在重连'
    : x.modelMissing ? 'Javis 还没接上模型'
    : asks.length ? waitingHead(asks)
    : (x.unread ?? 0) > 0 ? `Javis 有${cnCount(x.unread!)}条新通知`
    : x.mainlineRunning ? 'Javis 正在处理你的消息'
    : 'Javis 在线';
  if (x.headOnly) return `${head}。`;
  const parts: string[] = [];
  // A task that waits on the owner is said in the head, not as work under way.
  const stuck = x.offline ? 0 : asks.filter(w => w.task_id).length;
  const busy = Math.max(0, (s?.tasks_running ?? 0) + (s?.tasks_queued ?? 0) - stuck);
  if (busy) parts.push(`${cnCount(busy)}件事在办`);
  if (s?.tasks_unseen) parts.push(`${cnCount(s.tasks_unseen)}件事等你看`);
  if (x.modelMissing && !x.offline) parts.unshift('在 .env 里配好模型后重启后端');
  if (!parts.length && head === 'Javis 在线') parts.push('一切就绪，随时吩咐');
  return parts.length ? `${head}。${parts.join('，')}。` : `${head}。`;
}

/** The mini window's rows (javis.md §P3.33): waiting on the owner, then
    results nobody opened, then running, then queued. */
export const MINI_TASKS_MAX = 3;

export function miniTasks(tasks: JavisTask[]): { shown: JavisTask[]; more: number } {
  const rank = (t: JavisTask) => t.waiting ? 0 : t.status === 'running' ? 2 : t.status === 'queued' ? 3 : 1;
  const now = tasks.filter(t => t.status === 'running' || t.status === 'queued' || !t.seen)
    .sort((a, b) => rank(a) - rank(b));
  return { shown: now.slice(0, MINI_TASKS_MAX), more: Math.max(0, now.length - MINI_TASKS_MAX) };
}

/** How long a running task has been at it. */
export function taskMinutes(t: JavisTask, now: number): string {
  const started = t.started_at ? Date.parse(t.started_at) : NaN;
  if (!Number.isFinite(started)) return '';
  const m = Math.floor((now - started) / 60_000);
  if (m < 1) return '刚开始';
  return m < 60 ? `${m} 分钟` : `${Math.floor(m / 60)} 小时 ${m % 60} 分`;
}
