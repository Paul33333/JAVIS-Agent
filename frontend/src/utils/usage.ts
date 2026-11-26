/** Pure helpers of the account pages: chart scale, labels, invite links. */
import { formatTokens } from '../types';

/** The chart's top tick: the smallest clean value ≥ n. The ladder is fine
    enough that the tallest bar fills most of the plot, and every step halves
    to a clean midpoint tick. */
export function niceCeiling(n: number): number {
  if (!(n > 0)) return 1;
  const magnitude = 10 ** Math.floor(Math.log10(n));
  for (const step of [1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10]) {
    if (n <= step * magnitude) return step * magnitude;
  }
  return 10 * magnitude;
}

/** A compact axis label: "250K", not "250.0K". */
export function axisTokens(n: number): string {
  return formatTokens(n).replace('.0', '');
}

/** "2026-11-04" → "11/04". Parsed by hand: `new Date('2026-11-04')` is UTC
    midnight, which renders as the previous day west of Greenwich. */
export function shortDay(day: string): string {
  const [, month, date] = day.split('-');
  return `${month}/${date}`;
}

/** A 0–1 rate as a percentage; "—" when there is nothing to rate. */
export function formatRate(rate: number | null | undefined): string {
  return rate == null ? '—' : `${Math.round(rate * 100)}%`;
}

export function inviteLink(code: string, origin: string = window.location.origin): string {
  return `${origin}/register?invite=${encodeURIComponent(code)}`;
}

/** A stored UTC timestamp as a local date, or "—". */
export function formatDate(iso: string | null | undefined): string {
  if (!iso) return '—';
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? '—' : d.toLocaleDateString('zh-CN');
}

/** A turn's origin in the usage ledger (javis.md §P3.29). */
export type UsageSource = 'typed' | 'event' | 'javis_task' | 'scheduled' | 'other' | null;

export interface SourceRow {
  source: UsageSource;
  turns: number;
  total_tokens: number;
  sandbox_seconds: number;
  desktop_seconds: number;
  today_turns: number;
  today_tokens: number;
}

const SOURCE_LABELS: Record<string, [string, string]> = {
  typed: ['你发起的', '你输入的每一轮，任务对话里也算'],
  event: ['主线事件轮', '提醒、盯梢、任务结束时 Javis 自己起的一轮'],
  javis_task: ['后台任务', 'Javis 开的任务（dra-task）在后台跑的轮次'],
  scheduled: ['定时任务', '按计划触发的运行'],
  other: ['其他', ''],
};

/** [label, explanation] of an origin; rows recorded before origins existed
    have none. */
export function sourceLabel(source: UsageSource): [string, string] {
  return (source && SOURCE_LABELS[source]) || ['未分来源', '这项统计上线之前的记录'];
}

/** The order rows are shown in: the owner's own first, then the work nobody
    watches, then the rest. */
export function sortSources(rows: SourceRow[]): SourceRow[] {
  const order = ['typed', 'event', 'javis_task', 'scheduled', 'other'];
  const rank = (s: UsageSource) => (s ? order.indexOf(s) : order.length);
  return [...rows].sort((a, b) => rank(a.source) - rank(b.source));
}

/** The share of tokens spent by work nobody watched (event turns, tasks,
    scheduled runs), 0–1; null when nothing was spent. */
export function unattendedShare(rows: SourceRow[]): number | null {
  const total = rows.reduce((n, r) => n + r.total_tokens, 0);
  if (!total) return null;
  const away = rows
    .filter(r => r.source === 'event' || r.source === 'javis_task' || r.source === 'scheduled')
    .reduce((n, r) => n + r.total_tokens, 0);
  return away / total;
}

/** Billed sandbox time: "—" for none, "<1 分钟", "12 分钟", "1.5 小时". */
export function formatMinutes(seconds: number | null | undefined): string {
  if (!seconds || seconds <= 0) return '—';
  if (seconds < 60) return '<1 分钟';
  const minutes = seconds / 60;
  if (minutes < 90) return `${Math.round(minutes)} 分钟`;
  return `${(minutes / 60).toFixed(1).replace('.0', '')} 小时`;
}
