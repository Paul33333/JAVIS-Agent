/** Markdown → one line of readable text, for list rows and tooltips: a
    summary written for the transcript must not show its `**` and backticks. */
export function plainText(md: string | null | undefined, max = 240): string {
  if (!md) return '';
  let s = md.slice(0, max * 6)
    .replace(/```[\s\S]*?(```|$)/g, ' ')
    .replace(/<[^>\n]{1,60}>/g, ' ')
    .replace(/!\[([^\]]*)\]\([^)]*\)/g, '$1')
    .replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
    .replace(/^\s{0,3}(#{1,6}|>|[-*+]|\d+[.)])\s+/gm, '')
    .replace(/^\s*\|?[\s:|-]{3,}\|?\s*$/gm, ' ')
    .replace(/\|/g, ' ')
    .replace(/(\*\*|__|~~|`)/g, '')
    .replace(/(^|[\s（(])[*_](\S)/g, '$1$2')
    .replace(/\s+/g, ' ')
    .trim();
  if (s.length > max) s = `${s.slice(0, max).trimEnd()}…`;
  return s;
}

/** A turn's error as the chat row shows it: the backend writes "⚠️ Error: …"
    (and rows stored that way stay so), but the row draws its own icon. */
export function errorText(error: string): string {
  return error.trim().replace(/^⚠️?\s*/, '').replace(/^Error:\s*/, '');
}
