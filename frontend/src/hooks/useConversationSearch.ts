/**
 * Sidebar content search. Titles are filtered locally on every keystroke;
 * this hook adds the server-side search over questions and answers once the
 * user pauses (debounced) and the query is long enough to mean something.
 * A newer query aborts the request in flight, so results never arrive out
 * of order.
 */
import { useEffect, useState } from 'react';
import { apiHeaders } from '../store/chatStore';
import type { SearchResult } from '../types';

export const SEARCH_MIN_CHARS = 2;
const DEBOUNCE_MS = 250;

export interface ConversationSearch {
  /** The query these results belong to (null: none yet / below minimum). */
  query: string | null;
  results: SearchResult[];
  loading: boolean;
  error: boolean;
}

const IDLE: ConversationSearch = { query: null, results: [], loading: false, error: false };

/** `projectId` narrows the server search to that project's conversations. */
export function useConversationSearch(raw: string, projectId?: string): ConversationSearch {
  const q = raw.trim();
  const [state, setState] = useState<ConversationSearch>(IDLE);

  useEffect(() => {
    if (q.length < SEARCH_MIN_CHARS) {
      setState(IDLE);
      return;
    }
    setState(s => ({ ...s, loading: true, error: false }));
    const ctrl = new AbortController();
    const timer = setTimeout(async () => {
      try {
        const scope = projectId ? `&project_id=${encodeURIComponent(projectId)}` : '';
        const res = await fetch(`/api/conversations/search?q=${encodeURIComponent(q)}${scope}`, {
          headers: apiHeaders(), signal: ctrl.signal,
        });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        setState({ query: q, results: data.results || [], loading: false, error: false });
      } catch (err) {
        if ((err as Error).name === 'AbortError') return;
        setState({ query: q, results: [], loading: false, error: true });
      }
    }, DEBOUNCE_MS);
    return () => { clearTimeout(timer); ctrl.abort(); };
  }, [q, projectId]);

  return state;
}
