import { createContext } from 'react';
import type { Segment } from '../types';
import { classifyCommand } from './command';
import { parseToolResponse } from './toolResponse';

export interface SourceItem {
  url: string;
  host: string;
  title?: string;
  snippet?: string;
}

/** Consumed by CitationLink to show a hover card; keyed by normalized URL. */
export const SourcesContext = createContext<Map<string, SourceItem>>(new Map());

export function normalizeUrl(url: string): string {
  return url.replace(/\/+$/, '');
}

function hostOf(url: string): string | null {
  try {
    return new URL(url).hostname.replace(/^www\./, '');
  } catch {
    return null;
  }
}

function addSource(out: Map<string, SourceItem>, url: string, title?: string, snippet?: string) {
  const host = hostOf(url);
  if (!host) return;
  const key = normalizeUrl(url);
  const existing = out.get(key);
  // Prefer the entry that has a title (search results over bare url_fetch URLs).
  if (existing && existing.title) return;
  out.set(key, {
    url,
    host,
    title: title?.trim() || existing?.title,
    snippet: snippet?.trim() || existing?.snippet,
  });
}

/**
 * Parse dra-search output into sources. Handles both output formats:
 * JSON (`--output json`, array of {title,url,content}) and the default text
 * blocks (`--- Result N ---` / `Title:` / `URL:` / `Content:`).
 */
function parseSearchStdout(stdout: string, out: Map<string, SourceItem>) {
  const trimmed = stdout.trim();
  if (trimmed.startsWith('[')) {
    try {
      const arr = JSON.parse(trimmed);
      if (Array.isArray(arr)) {
        for (const r of arr) {
          if (r && typeof r.url === 'string') {
            addSource(out, r.url, typeof r.title === 'string' ? r.title : undefined,
              typeof r.content === 'string' ? r.content.slice(0, 300) : undefined);
          }
        }
        return;
      }
    } catch {
      // Truncated `--output json` — recover url/title pairs by regex.
      // Tavily results serialize url before title; [^{}] keeps the match
      // from crossing into the next result object.
      const pairRe = /"url":\s*"([^"]+)"[^{}]*?"title":\s*"([^"]*)"/g;
      let pm: RegExpExecArray | null;
      while ((pm = pairRe.exec(trimmed)) !== null) {
        addSource(out, pm[1], pm[2]);
      }
      return;
    }
  }
  const blockRe = /Title:[ \t]*(.+)\s*\n\s*URL:[ \t]*(\S+)(?:\s*\nScore:[^\n]*)?(?:\s*\nContent:[ \t]*([^\n]*))?/g;
  let m: RegExpExecArray | null;
  while ((m = blockRe.exec(stdout)) !== null) {
    addSource(out, m[2], m[1], m[3]?.slice(0, 300));
  }
}

/**
 * Build the source list for a message from its tool segments: search results
 * (title + snippet) plus URLs the agent read via dra-open-url.
 */
export function extractSources(segments: Segment[]): SourceItem[] {
  const callByIndex = new Map<number, { type: string; command: string }>();
  for (const s of segments) {
    if (s.type === 'tool_call' && s.toolIndex !== undefined) {
      const cmd = s.command || s.content;
      callByIndex.set(s.toolIndex, { type: classifyCommand(cmd), command: cmd });
    }
  }

  const out = new Map<string, SourceItem>();
  for (const s of segments) {
    if (s.type !== 'tool_resp' || s.toolIndex === undefined) continue;
    const call = callByIndex.get(s.toolIndex);
    if (!call) continue;
    if (call.type === 'search') {
      // parseToolResponse handles the truncated-JSON recovery.
      parseSearchStdout(parseToolResponse(s.responseText || s.content).stdout, out);
    } else if (call.type === 'url_fetch') {
      for (const u of call.command.match(/https?:\/\/[^\s"',]+/g) || []) {
        addSource(out, u);
      }
    }
  }
  return [...out.values()];
}
