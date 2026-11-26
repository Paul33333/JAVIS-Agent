/**
 * A Javis event message (messages.source === 'event', rendered by
 * javis.render_batch) split into the blocks the web UI shows as compact
 * cards. The message itself is the model's input: the long parts — a task's
 * `<task_report>`, a watch's `<watch_data>` — are for Javis to read, and the
 * owner reads Javis's own reply right below, so the cards keep them folded.
 *
 * Blocks start on a line `[定时提醒 · …]`, `[任务完成 · …]`, `[系统] …` etc.
 * after a blank line (javis.render_batch joins them with "\n\n"); a line like
 * that inside a fenced report or data section is content, not a new block.
 */

export type EventKind = 'reminder' | 'scheduled' | 'watch' | 'watch_paused' | 'task' | 'system' | 'other';

export interface EventBlock {
  kind: EventKind;
  /** done / failed / cancelled — task blocks only. */
  status?: 'done' | 'failed' | 'cancelled' | 'question';
  /** The bracketed head without its brackets, e.g. `任务完成 · 「X」· 11-18 17:16`. */
  head: string;
  /** /chat/<id> of a task's conversation. */
  link?: string;
  /** Short text shown under the head (a reminder's note, a failure reason, result files). */
  detail: string;
  /** A finished task's result files, relative to the task's workspace (the
      card opens each one from the task's conversation — the original). */
  files?: string[];
  /** The folded part (a task's report, a watch's data), without its fences. */
  folded?: string;
  foldedLabel?: string;
}

const HEADS: [RegExp, EventKind, EventBlock['status']?][] = [
  [/^\[定时提醒/, 'reminder'],
  [/^\[定时任务「/, 'scheduled'],
  [/^\[盯梢触发/, 'watch'],
  [/^\[盯梢暂停/, 'watch_paused'],
  [/^\[任务完成/, 'task', 'done'],
  [/^\[任务失败/, 'task', 'failed'],
  [/^\[任务已停止/, 'task', 'cancelled'],
  [/^\[任务提问/, 'task', 'question'],
  [/^\[系统\]/, 'system'],
];

const FENCES: [string, string, string][] = [
  ['<task_report>', '</task_report>', '任务回报'],
  ['<task_question>', '</task_question>', '任务的问题'],
  ['<watch_data>', '</watch_data>', '抓取的数据'],
];

/** "结果文件（…）：a、b" — the parenthesised note is for the model. */
const RESULT_FILES = /^结果文件(?:（[^）]*）)?：(.+)$/;

function headKind(line: string): [EventKind, EventBlock['status']?] | null {
  for (const [re, kind, status] of HEADS) if (re.test(line)) return [kind, status];
  return null;
}

/** Null when the text does not look like an event message at all (then the
    caller shows it as before). */
export function parseEventMessage(text: string): EventBlock[] | null {
  const lines = (text || '').split('\n');
  const raw: string[][] = [];
  let fence: string | null = null;
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const startsBlock = !fence && headKind(line) && (i === 0 || lines[i - 1].trim() === '');
    if (startsBlock || !raw.length) raw.push([]);
    raw[raw.length - 1].push(line);
    if (fence) {
      if (line.trim() === fence) fence = null;
    } else {
      const open = FENCES.find(([o]) => line.startsWith(o));
      if (open && !line.includes(open[1])) fence = open[1];
    }
  }
  if (!raw.length || !headKind(raw[0][0])) return null;
  return raw.map(parseBlock);
}

function parseBlock(blockLines: string[]): EventBlock {
  while (blockLines.length && blockLines[blockLines.length - 1].trim() === '') blockLines.pop();
  const first = blockLines[0] ?? '';
  const [kind, status] = headKind(first) ?? ['other', undefined];
  const close = first.indexOf(']');
  const head = close > 0 ? first.slice(1, close).trim() : first;
  const afterHead = close > 0 ? first.slice(close + 1).trim() : '';
  const link = /\/chat\/[A-Za-z0-9_-]+/.exec(first)?.[0];
  const detail: string[] = [];
  // A task head's tail is "task `id` · /chat/…": the card has its own link.
  if (afterHead && kind !== 'task') detail.push(afterHead);
  let folded: string[] | null = null;
  let foldedLabel: string | undefined;
  let inFence: string | null = null;
  let files: string[] | undefined;
  for (const line of blockLines.slice(1)) {
    if (inFence) {
      if (line.trim() === inFence) { inFence = null; continue; }
      folded!.push(line);
      continue;
    }
    const open = FENCES.find(([o]) => line.startsWith(o));
    if (open) {
      folded = folded ?? [];
      foldedLabel = open[2];
      // The opening line's own text is a note for the model ("全文用 …").
      const rest = line.slice(open[0].length);
      if (rest.includes(open[1])) folded.push(rest.slice(0, rest.indexOf(open[1])));
      else inFence = open[1];
      continue;
    }
    const rf = kind === 'task' ? RESULT_FILES.exec(line) : null;
    if (rf) {
      // `tasks/<id>/outputs/a.html` (javis.md §P3.19) or, before it, `outputs/a.html`.
      files = rf[1].split('、').map(f => f.trim().replace(/^tasks\/[0-9a-f]+\//, '')).filter(Boolean);
      continue;
    }
    detail.push(line);
  }
  // A task's question is short and the point: shown, and the rest of the block
  // (how Javis answers) is for the model.
  if (status === 'question') return { kind, status, head, link, detail: (folded ?? []).join('\n').trim() };
  return {
    kind, status, head, link,
    ...(files?.length ? { files } : {}),
    detail: detail.join('\n').trim(),
    ...(folded ? { folded: folded.join('\n').trim(), foldedLabel } : {}),
  };
}
