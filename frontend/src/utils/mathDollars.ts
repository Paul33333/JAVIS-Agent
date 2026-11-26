/**
 * Prices must not render as formulas.
 *
 * remark-math takes ANY two `$` on a line as inline math, so model answers
 * that talk money ("输入 $3.00/MTok · 输出 $15.00/MTok", "HK$423,553 跌至
 * HK$411,314") came out as italic KaTeX: 47 of 573 answers in one deployment (2026-11-16)
 * had such a line, against 11 with real LaTeX. Before remark sees the text,
 * this escapes every `$` that Pandoc's rules would not take as an inline-math
 * delimiter:
 *   - an opening `$` is followed by a non-space,
 *   - a closing `$` is preceded by a non-space and NOT followed by a digit.
 * `$x_i$`, `$E=mc^2$` stay math. `$$` (display math), code spans, fenced code
 * and already-escaped `\$` are left alone. Pairs are found within one line: an
 * inline formula broken across lines (rare in model output) shows as text.
 */
export function escapeNonMathDollars(src: string): string {
  if (!src.includes('$')) return src;
  const lines = src.split('\n');
  let fence: string | null = null;
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const m = line.match(/^\s*(`{3,}|~{3,})/);
    if (fence) {
      if (m && m[1][0] === fence[0] && m[1].length >= fence.length) fence = null;
      continue;
    }
    if (m) { fence = m[1]; continue; }
    if (line.includes('$')) lines[i] = fixLine(line);
  }
  return lines.join('\n');
}

/** One line: code spans as they are, the text between them fixed. */
function fixLine(line: string): string {
  let out = '';
  let pos = 0;
  for (const m of line.matchAll(/(`+)[^`]*?\1(?!`)/g)) {
    out += fixText(line.slice(pos, m.index)) + m[0];
    pos = (m.index ?? 0) + m[0].length;
  }
  return out + fixText(line.slice(pos));
}

const isSpace = (c: string | undefined) => c === undefined || /\s/.test(c);

function fixText(t: string): string {
  if (!t.includes('$')) return t;
  // Single `$` that could be delimiters (escaped ones and `$$` runs skipped).
  const dollars: number[] = [];
  for (let i = 0; i < t.length; i++) {
    if (t[i] === '\\') { i++; continue; }
    if (t[i] !== '$') continue;
    if (t[i + 1] === '$') {
      while (t[i + 1] === '$') i++;
      continue;
    }
    dollars.push(i);
  }
  const escape = new Set<number>();
  let k = 0;
  while (k < dollars.length) {
    const open = dollars[k];
    let close = -1;
    if (!isSpace(t[open + 1])) {
      for (let j = k + 1; j < dollars.length; j++) {
        const p = dollars[j];
        if (!isSpace(t[p - 1]) && !/\d/.test(t[p + 1] ?? '')) { close = j; break; }
      }
    }
    if (close < 0) {
      escape.add(open);
      k++;
      continue;
    }
    // A `$` Pandoc keeps inside the formula would end it early in remark.
    for (let j = k + 1; j < close; j++) escape.add(dollars[j]);
    k = close + 1;
  }
  if (escape.size === 0) return t;
  let out = '';
  for (let i = 0; i < t.length; i++) out += escape.has(i) ? '\\$' : t[i];
  return out;
}
