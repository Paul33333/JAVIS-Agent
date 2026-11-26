import { describe, it, expect } from 'vitest';
import { HTML_PREVIEW_SANDBOX, fencedCode, prepareHtmlPreview, relativeTo, resolverFrom } from './filePreview';
import type { FileResolver } from './fileRefs';

describe('prepareHtmlPreview', () => {
  const PRE = '<base href="about:srcdoc"><script>';

  it('puts the base + link guard right after the doctype, so the report keeps standards mode', () => {
    const out = prepareHtmlPreview('<!DOCTYPE html>\n<html><body>x</body></html>');
    expect(out.startsWith('<!DOCTYPE html>' + PRE)).toBe(true);
    expect(out.endsWith('\n<html><body>x</body></html>')).toBe(true);
  });

  it('finds the doctype after leading whitespace and comments, case-insensitively', () => {
    const out = prepareHtmlPreview('  <!-- generated -->\n<!doctype html><p>x</p>');
    expect(out.startsWith('  <!-- generated -->\n<!doctype html>' + PRE)).toBe(true);
  });

  it('prepends when there is no doctype', () => {
    expect(prepareHtmlPreview('<p>x</p>').startsWith(PRE)).toBe(true);
    expect(prepareHtmlPreview('<p>x</p>').endsWith('</script><p>x</p>')).toBe(true);
  });

  it('keeps the report itself unchanged', () => {
    const html = '<!DOCTYPE html><a href="#sec2">x</a><base href="https://x.test/">';
    const out = prepareHtmlPreview(html);
    expect(out.replace(/<base href="about:srcdoc"><script>[\s\S]*?<\/script>/, '')).toBe(html);
  });
});

describe('HTML_PREVIEW_SANDBOX', () => {
  it('never grants the app origin', () => {
    expect(HTML_PREVIEW_SANDBOX).not.toMatch(/allow-same-origin|allow-top-navigation/);
    expect(HTML_PREVIEW_SANDBOX).toMatch(/\ballow-scripts\b/);
  });
});

describe('fencedCode', () => {
  it('uses a plain ``` fence for code without backticks', () => {
    expect(fencedCode('print(1)', 'python')).toBe('```python\nprint(1)\n```');
  });

  it('outgrows the longest backtick run inside, so the block cannot end early', () => {
    const code = '"""\n```bash\nls\n```\n"""\nprint("after")';
    expect(fencedCode(code, 'python')).toBe('````python\n' + code + '\n````');
    expect(fencedCode('a ````` b')).toBe('``````\na ````` b\n``````');
  });
});

describe('relativeTo', () => {
  it('resolves against the file directory', () => {
    expect(relativeTo('outputs/report.md', 'fig.png')).toBe('outputs/fig.png');
    expect(relativeTo('outputs/report.md', './img/a.png')).toBe('outputs/img/a.png');
    expect(relativeTo('outputs/sub/report.md', '../fig.png')).toBe('outputs/fig.png');
    expect(relativeTo('report.md', 'fig.png')).toBe('fig.png');
    expect(relativeTo('outputs/report.md', 'fig.png?v=2#x')).toBe('outputs/fig.png');
  });

  it('leaves URLs, absolute paths, fragments and escapes above the root alone', () => {
    expect(relativeTo('outputs/r.md', 'https://x.test/a.png')).toBeNull();
    expect(relativeTo('outputs/r.md', 'data:image/png;base64,AA')).toBeNull();
    expect(relativeTo('outputs/r.md', '/home/user/outputs/a.png')).toBeNull();
    expect(relativeTo('outputs/r.md', '#sec')).toBeNull();
    expect(relativeTo('r.md', '../a.png')).toBeNull();
  });
});

describe('resolverFrom', () => {
  const known: Record<string, string> = { 'outputs/fig.png': 'U1', 'fig.png': 'U2', 'outputs/x.md': 'U3' };
  const base: FileResolver = ref => (known[ref] ? { path: ref, url: known[ref] } : null);

  it('prefers the file directory, then the workspace root', () => {
    const r = resolverFrom(base, 'outputs/report.md')!;
    expect(r('fig.png')?.url).toBe('U1');
    expect(r('outputs/x.md')?.url).toBe('U3');
    expect(r('missing.png')).toBeNull();
  });

  it('is null without a base resolver', () => {
    expect(resolverFrom(null, 'outputs/report.md')).toBeNull();
  });
});
