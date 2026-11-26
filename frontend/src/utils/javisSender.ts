/**
 * Who sent a task's message. Javis's own (messages.source 'javis_task') open
 * with a head line the model reads (steering.JAVIS_SENDER, javis.md §P3.36);
 * the UI shows it as a badge instead.
 */
const HEAD = /^\[来自 Javis · (主人发起|事件触发|继续原任务)\]\n/;

const SENDERS: Record<string, JavisSender['sender']> = { 主人发起: 'typed', 事件触发: 'event', 继续原任务: 'retry' };

export interface JavisSender {
  sender: 'typed' | 'event' | 'retry';
  label: string;
  /** The message without its head. */
  text: string;
}

/** null for a message without the head (before 2026-11-23, or the owner's). */
export function parseJavisSender(content: string): JavisSender | null {
  const m = HEAD.exec(content);
  if (!m) return null;
  return { sender: SENDERS[m[1]], label: `来自 Javis · ${m[1]}`, text: content.slice(m[0].length) };
}
