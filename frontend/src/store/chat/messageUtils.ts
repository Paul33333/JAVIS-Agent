/**
 * Pure transcript helpers: the legacy marker parser for old DB rows, and the
 * `history` a turn sends.
 */
import type { Message, Segment } from '../../types';
import { TOOL_CALL_RE, TOOL_RESP_RE, THINK_RE } from '../../types';

/** Legacy: used only for loading old DB messages without segments JSON. */
interface ContentMatch {
  kind: 'think' | 'tc' | 'tr';
  startPos: number;
  endPos: number;
  content: string;
  index: number;
  exitCode?: number;
}

/** Legacy: parse DRA marker content into segments. Used for old DB messages fallback. */
export function parseContentIntoInitialSegments(content: string): Segment[] {
  const segments: Segment[] = [];
  const now = Date.now() / 1000;

  const matches: ContentMatch[] = [];

  const thRe = new RegExp(THINK_RE.source, 'g');
  let m: RegExpExecArray | null;
  while ((m = thRe.exec(content)) !== null) {
    matches.push({ kind: 'think', startPos: m.index, endPos: m.index + m[0].length, content: m[1], index: 0 });
  }

  const tcRe = new RegExp(TOOL_CALL_RE.source, 'g');
  while ((m = tcRe.exec(content)) !== null) {
    matches.push({ kind: 'tc', startPos: m.index, endPos: m.index + m[0].length, content: m[2], index: parseInt(m[1]) });
  }

  const trRe = new RegExp(TOOL_RESP_RE.source, 'g');
  while ((m = trRe.exec(content)) !== null) {
    let exitCode: number | undefined;
    try { exitCode = JSON.parse(m[2]).exit_code; } catch { /* ignore */ }
    matches.push({ kind: 'tr', startPos: m.index, endPos: m.index + m[0].length, content: m[2], index: parseInt(m[1]), exitCode });
  }

  matches.sort((a, b) => a.startPos - b.startPos);

  let pos = 0;
  for (const match of matches) {
    const before = content.slice(pos, match.startPos).trim();
    if (before) {
      segments.push({ type: 'answer', content: before, startTime: now });
    }
    if (match.kind === 'think') {
      segments.push({ type: 'think', content: match.content, startTime: now });
    } else if (match.kind === 'tc') {
      segments.push({
        type: 'tool_call', content: match.content, startTime: now,
        toolIndex: match.index, command: match.content,
      });
    } else {
      segments.push({
        type: 'tool_resp', content: match.content, startTime: now,
        toolIndex: match.index, responseText: match.content, exitCode: match.exitCode,
      });
    }
    pos = Math.max(pos, match.endPos);
  }

  const remainder = content.slice(pos).trim();
  if (remainder) {
    segments.push({ type: 'answer', content: remainder, startTime: now });
  }

  if (segments.length === 0 && content.trim()) {
    segments.push({ type: 'answer', content: content.trim(), startTime: now });
  }

  return segments;
}
