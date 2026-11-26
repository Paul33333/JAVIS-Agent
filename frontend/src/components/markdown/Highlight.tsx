/** Search-term highlighting shared by the sidebar and project search. */
import type { ReactNode } from 'react';

/** `text` with every (ASCII-case-insensitive) occurrence of `q` marked —
    built from React nodes, the server's snippets are never parsed as HTML. */
export default function Highlight({ text, q }: { text: string; q: string }) {
  if (!q) return <>{text}</>;
  const lower = text.toLowerCase();
  const needle = q.toLowerCase();
  const parts: ReactNode[] = [];
  let i = 0;
  for (let j = lower.indexOf(needle); j >= 0; j = lower.indexOf(needle, i)) {
    if (j > i) parts.push(text.slice(i, j));
    parts.push(
      <mark key={j} className="bg-warn-wash text-inherit rounded-sm px-px">
        {text.slice(j, j + q.length)}
      </mark>,
    );
    i = j + q.length;
  }
  parts.push(text.slice(i));
  return <>{parts}</>;
}
