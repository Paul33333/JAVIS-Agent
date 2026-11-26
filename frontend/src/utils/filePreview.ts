import type { FileResolver } from './fileRefs';

/**
 * Sandbox flags of every agent-HTML frame (the preview panel and 新窗口).
 * Never `allow-same-origin`: the report must not run as this app.
 * - popups: links to the web open in a new tab (inside the frame, most sites
 *   refuse to be framed, and the preview was replaced by an error page).
 * - popups-to-escape-sandbox: that tab is an ordinary page of its own origin,
 *   so the site works there (a sandboxed popup has an opaque origin: no
 *   cookies, no localStorage). It never gets this app's origin either way.
 * - downloads: a report's own 导出 / 保存图片 buttons (CSV export, ECharts).
 */
export const HTML_PREVIEW_SANDBOX = 'allow-scripts allow-popups allow-popups-to-escape-sandbox allow-downloads';

/*
 * Why the report needs a guard at all: a srcdoc document resolves relative
 * URLs against its PARENT's URL. A report's menu `<a href="#sec2">` became
 * `http://<app>/chat/<id>#sec2`, a different document from `about:srcdoc`, so
 * the click loaded the app itself into the sandboxed frame, where its scripts
 * are blocked by CORS: a blank preview (measured live, 2026-11-12). The same
 * for `href="#"` without `return false`, `location.href = '#x'` and links to
 * sibling files.
 *
 * `<base href="about:srcdoc">` makes `#x` resolve to `about:srcdoc#x`, an
 * in-page jump (links and script assignments alike). The click handler takes
 * what remains: web links open in a new tab, anything else that would replace
 * the report (`page2.html`, `about:blank`) is dropped. It listens on the
 * document in the bubble phase, so the report's own handlers run first and a
 * menu that calls preventDefault() is left alone.
 */
const LINK_GUARD = `(function () {
  document.addEventListener('click', function (e) {
    if (e.defaultPrevented) return;
    var el = e.target;
    if (el && el.nodeType !== 1) el = el.parentNode;
    var a = el && el.closest ? el.closest('a, area') : null;
    if (!a) return;
    var raw = a.getAttribute('href');
    if (raw == null) raw = a.getAttribute('xlink:href');
    if (raw == null) return;
    var url = null;
    try { url = new URL(raw, document.baseURI); } catch (_) { url = null; }
    if (url) {
      if (url.protocol === 'javascript:') return;
      if (url.href.indexOf('about:srcdoc#') === 0) return;
      if ((url.protocol === 'blob:' || url.protocol === 'data:') && a.hasAttribute('download')) return;
    }
    e.preventDefault();
    if (url && /^(https?|mailto|tel):$/.test(url.protocol)) window.open(url.href, '_blank', 'noopener');
  });
})();`;

const PREAMBLE = `<base href="about:srcdoc"><script>${LINK_GUARD}</script>`;

/** A leading doctype (after whitespace / a BOM / comments) stays first:
    anything before it would put the report into quirks mode. */
const LEADING_DOCTYPE = /^\s*(?:<!--[\s\S]*?-->\s*)*<!doctype[^>]*>/i;

/** The srcdoc of an agent-HTML frame: the report with the link guard in front. */
export function prepareHtmlPreview(html: string): string {
  const m = LEADING_DOCTYPE.exec(html);
  if (!m) return PREAMBLE + html;
  return m[0] + PREAMBLE + html.slice(m[0].length);
}

/** A Markdown code block that holds `code` verbatim: the fence is longer than
    any backtick run inside, so a report that quotes ``` (an HTML report on
    Markdown, a docstring) no longer ends the block early. */
export function fencedCode(code: string, lang = ''): string {
  let longest = 0;
  for (const run of code.match(/`+/g) || []) longest = Math.max(longest, run.length);
  const fence = '`'.repeat(Math.max(3, longest + 1));
  return `${fence}${lang}\n${code}\n${fence}`;
}

/** `ref` as a workspace path, relative to the directory of `filePath`
    (`outputs/report.md` + `fig.png` → `outputs/fig.png`). Null for what is
    not a plain relative path: a URL, an absolute path, a fragment, or `..`
    above the workspace root. */
export function relativeTo(filePath: string, ref: string): string | null {
  const path = ref.trim().replace(/[?#].*$/, '');
  if (!path || /^([a-z][a-z0-9+.-]*:|\/)/i.test(path)) return null;
  const parts = filePath.split('/').slice(0, -1);
  for (const seg of path.split('/')) {
    if (seg === '' || seg === '.') continue;
    if (seg === '..') {
      if (parts.length === 0) return null;
      parts.pop();
    } else {
      parts.push(seg);
    }
  }
  return parts.length ? parts.join('/') : null;
}

/** The conversation's file resolver as seen from a previewed file: a relative
    reference means the file's own directory first (how the agent wrote it,
    and how any Markdown viewer reads it), then the workspace root. */
export function resolverFrom(base: FileResolver | null, filePath: string): FileResolver | null {
  if (!base) return null;
  return ref => {
    const rel = relativeTo(filePath, ref);
    return (rel && base(rel)) || base(ref);
  };
}
