/**
 * When a message was written: the user's question when it was sent, an
 * answer when its turn finished (messages.created_at, browser local time).
 */

const WEEKDAYS = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'];
const pad = (n: number) => String(n).padStart(2, '0');

/** messages.created_at → epoch ms. The column is ISO with an offset; one
    without is UTC (the server writes UTC), never browser-local. */
export function parseServerTime(raw: unknown): number | undefined {
  if (typeof raw !== 'string' || !raw) return undefined;
  const iso = /[zZ]|[+-]\d\d:?\d\d$/.test(raw) ? raw : `${raw.replace(' ', 'T')}Z`;
  const t = Date.parse(iso);
  return Number.isNaN(t) ? undefined : t;
}

/** "14:08" today, "11-07 14:08" this year, "2025-11-07 14:08" before. */
export function formatMessageTime(ms: number, now: number = Date.now()): string {
  const d = new Date(ms);
  const n = new Date(now);
  const hm = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
  if (d.getFullYear() !== n.getFullYear()) {
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hm}`;
  }
  if (d.getMonth() === n.getMonth() && d.getDate() === n.getDate()) return hm;
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hm}`;
}

/** "2026-11-07 周五 14:08", for the tooltip. */
export function formatMessageTimeFull(ms: number): string {
  const d = new Date(ms);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${WEEKDAYS[d.getDay()]} `
    + `${pad(d.getHours())}:${pad(d.getMinutes())}`;
}
