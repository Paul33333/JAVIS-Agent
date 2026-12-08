/**
 * What a page holds of a conversation (frontend.md "Loading a conversation").
 *
 * A conversation never has to end: the main line had 400 turns and 46 MB of
 * process after three weeks, while its answers were 0.4 MB, and the page read
 * and rendered all of it — again on every event turn. So a page holds its last
 * turns (`PAGE_TURNS`, more as the reader scrolls up), the earlier questions
 * only as the outline's list (`olderTurns`), and a settled turn's process only
 * once it is opened (`processPartial` → GET …/messages/{id}/segments).
 */
import type { Message, MessageSource, Segment } from '../../types';
import { parseSkillNames, parseTokenUsage } from '../../types';
import { parseServerTime } from '../../utils/messageTime';
import { parseContentIntoInitialSegments } from './messageUtils';

/** Turns per request: the first screen, and each step back. */
export const PAGE_TURNS = 30;
/** The server's cap on one request (routers/conversations.py PAGE_MAX_TURNS). */
export const PAGE_MAX_TURNS = 200;

/** A question before the loaded turns: the outline lists it, a jump loads it.
    The long folded parts of an event message are left out by the server. */
export interface OlderTurn {
  dbId: number;
  content: string;
  source?: MessageSource;
  createdAt?: number;
}

/** A message's id in the page: from its row, so a reload, a step back or an
    outline entry names the same message. Messages this page created itself
    (a question just sent, its streamed answer) carry a generated id and no
    `dbId` until the page refreshes from the server. */
export function rowMessageId(dbId: number): string {
  return `db-${dbId}`;
}

const SOURCES = ['scheduled', 'event', 'javis_task'] as const;

function parseSource(raw: unknown): MessageSource | undefined {
  return SOURCES.find(v => v === raw);
}

/** A `messages` row as the server sends it → a Message. */
export function rowToMessage(m: Record<string, unknown>): Message {
  const content = (m.content as string) || '';
  const dbSegments = m.segments as string | undefined;
  let segs: Segment[];
  if (dbSegments && dbSegments !== '[]') {
    try {
      segs = JSON.parse(dbSegments) as Segment[];
    } catch {
      // Fall back to regex parsing if segments JSON is malformed
      segs = parseContentIntoInitialSegments(content);
    }
  } else {
    segs = parseContentIntoInitialSegments(content);
  }
  const dbId = typeof m.id === 'number' ? m.id : undefined;
  return {
    id: dbId != null ? rowMessageId(dbId) : String(m.id ?? ''),
    dbId,
    role: m.role as Message['role'],
    content,
    segments: segs,
    processPartial: m.process === 'partial' || undefined,
    filesUrl: typeof m.files_url === 'string' ? JSON.parse(m.files_url) : ((m.files_url as Record<string, string>) || {}),
    picsUrl: typeof m.pics_url === 'string' ? JSON.parse(m.pics_url) : ((m.pics_url as string[]) || []),
    isStreaming: false,
    // Both columns are nullable in SQLite, so they arrive as JSON null —
    // normalize to undefined rather than pretending the cast is true.
    searchCount: (m.search_count as number | null) ?? undefined,
    processingTime: (m.processing_time as number | null) ?? undefined,
    // token_usage is a TEXT JSON column (null for pre-token / failed turns).
    tokenUsage: parseTokenUsage(m.token_usage),
    // Failed turns are persisted flagged — the error and the retry
    // button must survive a refresh.
    error: (m.error as string | null | undefined) || undefined,
    source: parseSource(m.source),
    skills: parseSkillNames(m.skills),
    createdAt: parseServerTime(m.created_at),
  };
}

export function rowToOlderTurn(o: Record<string, unknown>): OlderTurn {
  return {
    dbId: o.id as number,
    content: (o.content as string) || '',
    source: parseSource(o.source),
    createdAt: parseServerTime(o.created_at),
  };
}

/** An unloaded question as the outline's turn: the same id its message will
    have once loaded. */
export function olderTurnMessage(t: OlderTurn): Message {
  return {
    id: rowMessageId(t.dbId), dbId: t.dbId, role: 'user', content: t.content,
    segments: [], filesUrl: {}, picsUrl: [], isStreaming: false,
    source: t.source, createdAt: t.createdAt,
  };
}

/** The newest message that came from the server (the anchor of a refresh). */
export function lastDbId(messages: Message[]): number | undefined {
  for (let i = messages.length - 1; i >= 0; i--) {
    const id = messages[i].dbId;
    if (id != null) return id;
  }
  return undefined;
}

/** The page's messages after a refresh: everything up to the anchor stays
    (its rows did not change), what this page added itself after it (a turn
    it sent, a recovered answer) gives way to the rows the server has now. */
export function mergeTail(messages: Message[], anchor: number, rows: Message[]): Message[] {
  const at = messages.findIndex(m => m.dbId === anchor);
  return [...messages.slice(0, at + 1), ...rows];
}

/** Every turn's result files, oldest first, a later turn's URL winning. */
export function mergeResultFiles(base: Record<string, string>, messages: Message[]): Record<string, string> {
  const files = { ...base };
  for (const m of messages) {
    if (m.role === 'assistant' && m.filesUrl) Object.assign(files, m.filesUrl);
  }
  return files;
}
