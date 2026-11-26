import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import MarkdownContent from './MarkdownContent';

// KaTeX is pinned past what rehype-katex / remark-math ask for (package.json
// `overrides`, for GHSA-238p-pmpm-9mq7): formulas must still render through
// them, and KaTeX's `trust` stays off (no \href / \htmlClass, the /share
// page renders others' content on this origin).
describe('math in Markdown', () => {
  const html = (s: string) => renderToStaticMarkup(<MarkdownContent content={s} />);

  it('inline and display formulas render with KaTeX', () => {
    const inline = html('公式 $E=mc^2$ 成立');
    expect(inline).toContain('class="katex"');
    expect(inline).toContain('<annotation encoding="application/x-tex">E=mc^2</annotation>');
    const display = html('$$\n\\sum_{i=1}^{n} x_i\n$$');
    expect(display).toContain('katex-display');
    expect(display).not.toContain('katex-error');
  });

  it('untrusted commands do not become links or classes', () => {
    const out = html('$\\href{javascript:alert(1)}{x}$ $\\htmlClass{evil}{y}$');
    expect(out).not.toContain('href="javascript:');
    expect(out).not.toContain('class="evil"');
  });
});
