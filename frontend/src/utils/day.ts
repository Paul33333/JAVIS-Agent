/**
 * Javis's day: what happened and what is due, from the stores the app already
 * keeps (scheduled tasks, dra-task tasks, follow-ups, notices). Pure, so the
 * band and the desk show the same day.
 */
import type { ScheduledTask } from '../types';
import type { JavisNotice, JavisTask } from '../store/javisStore';
import { plainText } from './plainText';

export type MarkState = 'done' | 'failed' | 'running' | 'next' | 'notice';

export interface DayMark {
  id: string;
  at: number;
  state: MarkState;
  label: string;
  to: string;
}

export interface DayInput {
  scheduled: ScheduledTask[];
  tasks: JavisTask[];
  followups: { id: string; note: string; due: string | null }[];
  notices: JavisNotice[];
  mainlineId: string | null;
}

const ms = (iso: string | null | undefined) => {
  const t = iso ? Date.parse(iso) : NaN;
  return Number.isFinite(t) ? t : null;
};

export function startOfDay(now: number): number {
  const d = new Date(now);
  return new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
}

/** Everything on today's axis, in time order. */
export function dayMarks(x: DayInput, now: number): DayMark[] {
  const from = startOfDay(now);
  const to = from + 86_400_000;
  const out: DayMark[] = [];
  const add = (m: DayMark) => { if (m.at >= from && m.at < to) out.push(m); };
  for (const t of x.scheduled) {
    const last = t.last_run;
    const at = ms(last?.started_at);
    if (last && at != null) {
      add({
        id: `run-${t.id}`, at, label: t.name, to: `/tasks/${t.id}`,
        state: last.status === 'running' ? 'running' : last.status === 'succeeded' ? 'done' : 'failed',
      });
    }
    const next = ms(t.next_run_at);
    if (t.enabled && next != null && next >= now) {
      add({ id: `next-${t.id}`, at: next, label: t.name, to: `/tasks/${t.id}`, state: 'next' });
    }
  }
  for (const t of x.tasks) {
    const at = ms(t.finished_at) ?? ms(t.started_at) ?? ms(t.created_at);
    if (at == null) continue;
    add({
      id: `task-${t.id}`, at, label: t.title, to: t.conversation_id ? `/chat/${t.conversation_id}` : '/javis',
      state: t.status === 'queued' || t.status === 'running' ? 'running' : t.status === 'done' ? 'done' : 'failed',
    });
  }
  const known = new Set(x.scheduled.map(t => t.id));
  for (const f of x.followups) {
    const at = ms(f.due);
    if (at != null && at >= now && !known.has(f.id)) {
      add({ id: `fu-${f.id}`, at, label: plainText(f.note, 60), to: '/javis?tab=followups', state: 'next' });
    }
  }
  for (const n of x.notices) {
    const at = ms(n.created_at);
    if (at != null) add({ id: `no-${n.id}`, at, label: plainText(n.text, 60), to: '/javis?tab=notices', state: 'notice' });
  }
  return out.sort((a, b) => a.at - b.at);
}

export interface AgendaItem { id: string; at: number; title: string; to: string; kind: 'scheduled' | 'followup' }

/** What comes next, soonest first. */
export function agenda(x: Pick<DayInput, 'scheduled' | 'followups'>, now: number): AgendaItem[] {
  const out: AgendaItem[] = [];
  const known = new Set<string>();
  for (const t of x.scheduled) {
    const at = ms(t.next_run_at);
    if (!t.enabled || at == null || at < now) continue;
    known.add(t.id);
    const followup = t.created_by === 'agent';
    out.push({
      id: t.id, at, title: followup ? plainText(t.prompt || t.name, 80) : t.name,
      to: followup ? '/javis?tab=followups' : `/tasks/${t.id}`, kind: followup ? 'followup' : 'scheduled',
    });
  }
  for (const f of x.followups) {
    const at = ms(f.due);
    if (at == null || at < now || known.has(f.id)) continue;
    out.push({ id: f.id, at, title: plainText(f.note, 80), to: '/javis?tab=followups', kind: 'followup' });
  }
  return out.sort((a, b) => a.at - b.at);
}

const WEEK = ['日', '一', '二', '三', '四', '五', '六'];

/** 今天 / 明天 / 昨天 / 11月26日 周四. */
export function dayLabel(at: number, now: number): string {
  const days = Math.round((startOfDay(at) - startOfDay(now)) / 86_400_000);
  if (days === 0) return '今天';
  if (days === 1) return '明天';
  if (days === -1) return '昨天';
  const d = new Date(at);
  const year = d.getFullYear() !== new Date(now).getFullYear() ? `${d.getFullYear()}年` : '';
  return `${year}${d.getMonth() + 1}月${d.getDate()}日 周${WEEK[d.getDay()]}`;
}

export function clock(at: number): string {
  const d = new Date(at);
  return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
}

export function longDate(now: number): string {
  const d = new Date(now);
  return `${d.getMonth() + 1}月${d.getDate()}日 周${WEEK[d.getDay()]}`;
}
