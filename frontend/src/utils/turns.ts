import type { Message } from '../types';
import { parseEventMessage, type EventBlock } from './javisEvent';
import { parseJavisSender } from './javisSender';

export interface Turn {
  /** 1-based turn number */
  turnNumber: number;
  /** The user's question that started this turn */
  userMessage: Message;
}

/**
 * Derive conversation turns from a flat array of messages: one per user
 * question (a turn is that question plus the answer after it).
 *
 * Deliberately nothing from the answer: the outline subscribes to the user
 * messages only, so a streaming answer never re-renders it.
 */
export function deriveTurns(messages: Message[]): Turn[] {
  return messages
    .filter(m => m.role === 'user')
    .map((m, i) => ({ turnNumber: i + 1, userMessage: m }));
}

/** A turn's label in the outline: one line of text, its length left to CSS. */
export function turnTitle(text: string): string {
  const oneLine = text.replace(/\s+/g, ' ').trim();
  return oneLine ? oneLine.slice(0, 200) : '（无文字内容）';
}

/**
 * The turn being read: the last one whose question has scrolled above the
 * anchor line. `tops` are its questions' offsets from the scrollport's top
 * (null: not rendered). At the very bottom it is always the last turn, whose
 * question may never reach the anchor when the answer is short.
 */
export function activeTurnIndex(tops: (number | null)[], anchor: number, atBottom: boolean): number {
  if (tops.length === 0) return -1;
  if (atBottom) return tops.length - 1;
  let active = 0;
  tops.forEach((top, i) => {
    if (top !== null && top <= anchor) active = i;
  });
  return active;
}

export type OutlinePref = 'open' | 'closed' | null;

/**
 * Card or rail. An open side panel always gets the rail: the column is narrow
 * then. An explicit choice comes next. With none, the card only appears when
 * the gutter beside the transcript can hold it, so it never covers the text.
 */
export function outlineMode(pref: OutlinePref, fits: boolean, panelOpen: boolean): 'card' | 'rail' {
  if (panelOpen || pref === 'closed') return 'rail';
  return pref === 'open' || fits ? 'card' : 'rail';
}

// ── The main line's outline (javis.md §P3.30): event turns, days, a filter ──

/** Turns Javis started itself (its events, its messages to a task) or a schedule fired: not the
    owner's own words. */
export function isOwnTurn(m: Message): boolean {
  return m.source !== 'event' && m.source !== 'scheduled' && m.source !== 'javis_task';
}

export interface TurnLabel {
  text: string;
  /** Set for an event turn: its first event (the outline shows its icon). */
  event?: EventBlock;
}

/** "11-20 15:45" at the end of an event head: the row's time says it. */
const HEAD_TIME = /\s*·\s*\d{1,2}-\d{1,2} \d{1,2}:\d{2}\s*$/;

function eventText(b: EventBlock): string {
  const head = b.head.replace(HEAD_TIME, '').trim();
  const firstLine = (s: string) => s.split('\n').map(l => l.trim()).find(l => l && !/[：:]$/.test(l)) ?? '';
  if (b.kind === 'task') {
    // 任务完成 · 「X」 → 任务完成 · X
    return head.replace(/「([^」]*)」/, '$1');
  }
  if (b.kind === 'scheduled') return head.replace(/^定时任务「([^」]*)」.*$/, '定时任务 · $1');
  const note = firstLine(b.detail).replace(/^你设的盯梢\s*\S+\s*/, '');
  return note ? `${head} · ${note}` : head;
}

/** A turn's outline label: the owner's words, or for an event turn its
    first event in a few words ("任务完成 · X", "定时提醒 · …"), never the
    raw text written for the model. */
export function turnLabel(m: Message): TurnLabel {
  if (m.source === 'event') {
    const blocks = (parseEventMessage(m.content) ?? []).filter(b => b.kind !== 'system');
    if (blocks.length) {
      const more = blocks.length > 1 ? ` 等 ${blocks.length} 件` : '';
      return { text: turnTitle(eventText(blocks[0]) + more), event: blocks[0] };
    }
  }
  return { text: turnTitle((m.source === 'javis_task' && parseJavisSender(m.content)?.text) || m.content) };
}

function pad(n: number): string {
  return String(n).padStart(2, '0');
}

/** The local calendar day of an epoch-ms time, "YYYY-MM-DD". */
export function dayKey(ms: number): string {
  const d = new Date(ms);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

const WEEKDAYS = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'];

/** 今天 / 昨天 / 11月18日 周二 (with the year when it is not this year). */
export function dayLabel(key: string, now: Date = new Date()): string {
  const [y, m, d] = key.split('-').map(Number);
  const day = new Date(y, m - 1, d);
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const diff = Math.round((today.getTime() - day.getTime()) / 86_400_000);
  if (diff === 0) return '今天';
  if (diff === 1) return '昨天';
  const base = `${m}月${d}日 ${WEEKDAYS[day.getDay()]}`;
  return y === now.getFullYear() ? base : `${y}年${base}`;
}

export interface TurnGroup {
  /** The day's label; null when the conversation spans one day only. */
  label: string | null;
  /** The turns shown, with their index among ALL turns (the scrollspy's). */
  items: { turn: Turn; index: number }[];
}

/**
 * The outline's rows, by day once the conversation spans more than one, and
 * only the owner's own turns when `onlyOwn`. A turn with no time yet (still
 * running) belongs to the day before it, or today.
 */
export function groupTurns(turns: Turn[], onlyOwn: boolean, now: Date = new Date()): TurnGroup[] {
  const keys: string[] = [];
  let last = dayKey(now.getTime());
  turns.forEach((t, i) => {
    const at = t.userMessage.createdAt;
    last = at != null ? dayKey(at) : (i > 0 ? keys[i - 1] : last);
    keys.push(last);
  });
  const multiDay = new Set(keys).size > 1;
  const groups: TurnGroup[] = [];
  turns.forEach((turn, index) => {
    if (onlyOwn && !isOwnTurn(turn.userMessage)) return;
    const label = multiDay ? dayLabel(keys[index], now) : null;
    const tail = groups[groups.length - 1];
    if (tail && tail.label === label) tail.items.push({ turn, index });
    else groups.push({ label, items: [{ turn, index }] });
  });
  return groups;
}

/** Whether a turn starts a new day (the rail leaves a gap before it). */
export function startsNewDay(turns: Turn[], index: number): boolean {
  if (index === 0) return false;
  const at = turns[index].userMessage.createdAt;
  const before = turns[index - 1].userMessage.createdAt;
  return at != null && before != null && dayKey(at) !== dayKey(before);
}
