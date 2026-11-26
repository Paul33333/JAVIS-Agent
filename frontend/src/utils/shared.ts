/** Helpers of the public share page and the share dialog. */
import type { SourceItem } from './sources';

/** The server's source list → the shape SourcesBar and citation cards take.
    A URL that doesn't parse as http(s) is dropped, whatever the server sent. */
export function sharedSources(raw: { url: string; title?: string | null; snippet?: string | null }[] | undefined): SourceItem[] {
  const out: SourceItem[] = [];
  for (const s of raw || []) {
    try {
      const u = new URL(s.url);
      if (u.protocol !== 'http:' && u.protocol !== 'https:') continue;
      out.push({ url: s.url, host: u.hostname.replace(/^www\./, ''), title: s.title || undefined, snippet: s.snippet || undefined });
    } catch { /* not a URL */ }
  }
  return out;
}

/** A link only this machine can open: the page lives on the service itself, so
    `localhost` means the reader's own computer. */
export function isLocalOnlyUrl(url: string): boolean {
  try {
    const host = new URL(url).hostname.replace(/^\[|\]$/g, '');
    return host === 'localhost' || host === '::1' || host === '0.0.0.0' || /^127(\.\d{1,3}){3}$/.test(host);
  } catch {
    return false;
  }
}
