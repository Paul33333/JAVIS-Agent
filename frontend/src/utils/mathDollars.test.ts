import { describe, expect, it } from 'vitest';
import { escapeNonMathDollars as fix } from './mathDollars';

describe('escapeNonMathDollars', () => {
  it('prices stay text (real answers that rendered as formulas)', () => {
    expect(fix('输入 $3.00/MTok · 输出 $15.00/MTok · 缓存命中 $0.30/MTok'))
      .toBe('输入 \\$3.00/MTok · 输出 \\$15.00/MTok · 缓存命中 \\$0.30/MTok');
    expect(fix('| Bitcoin Magazine | ~$63,748 ~ $64,757 | +1%~3.5% |'))
      .toBe('| Bitcoin Magazine | ~\\$63,748 ~ \\$64,757 | +1%~3.5% |');
    expect(fix('净资产从 HK$423,553 跌至 HK$411,314'))
      .toBe('净资产从 HK\\$423,553 跌至 HK\\$411,314');
    expect(fix('$8,000 亿+ 确认情景 A，<$7,000 亿则触发情景 B'))
      .toBe('\\$8,000 亿+ 确认情景 A，<\\$7,000 亿则触发情景 B');
    expect(fix('估值 $39B')).toBe('估值 \\$39B');
  });

  it('real inline math is untouched', () => {
    for (const s of ['$E=mc^2$', '公式 $x_i$ 与 $y$ 相关', '其中 $\\alpha + \\beta$ 为常数', '$O(n^2)$。']) {
      expect(fix(s)).toBe(s);
    }
  });

  it('display math, code and escaped dollars are left alone', () => {
    const s = '$$\n\\sum_i x_i\n$$\n行内 $$a+b$$ 也是';
    expect(fix(s)).toBe(s);
    expect(fix('运行 `echo $HOME $PATH` 看看')).toBe('运行 `echo $HOME $PATH` 看看');
    expect(fix('```bash\nprice=$5; echo $price\n```')).toBe('```bash\nprice=$5; echo $price\n```');
    expect(fix('已转义 \\$5 和 $6')).toBe('已转义 \\$5 和 \\$6');
  });

  it('a code span splits the line: dollars on either side pair only with their own side', () => {
    expect(fix('$5 `$x$` $6')).toBe('\\$5 `$x$` \\$6');
  });

  it('follows Pandoc where the two disagree with remark', () => {
    // closing `$` before a digit is not a closer
    expect(fix('$x$5')).toBe('\\$x\\$5');
    // opening `$` before a space is not an opener
    expect(fix('$ x$')).toBe('\\$ x\\$');
    // Pandoc keeps a rejected `$` inside the formula; remark would end there
    expect(fix('$5 and $x$')).toBe('$5 and \\$x$');
  });

  it('pairs only within a line', () => {
    expect(fix('价格 $5\n另一行 $6')).toBe('价格 \\$5\n另一行 \\$6');
  });

  it('no dollar, no work', () => {
    const s = '普通文本';
    expect(fix(s)).toBe(s);
  });
});

describe('through the real renderer (remark-math + KaTeX)', () => {
  it('prices render as text, formulas as KaTeX', async () => {
    const { createElement } = await import('react');
    const { renderToStaticMarkup } = await import('react-dom/server');
    const { default: MarkdownContent } = await import('../components/markdown/MarkdownContent');
    const html = (content: string) => renderToStaticMarkup(createElement(MarkdownContent, { content }));
    const price = html('净资产从 HK$423,553 跌至 HK$411,314，输入 $3.00/MTok · 输出 $15.00/MTok');
    expect(price).not.toContain('katex');
    expect(price).toContain('HK$423,553 跌至 HK$411,314');
    expect(price).toContain('$3.00/MTok');
    expect(html('其中 $x_i$ 为样本')).toContain('katex');
    expect(html('| 来源 | 价格 |\n|---|---|\n| A | ~$63,748 ~ $64,757 |')).not.toContain('katex');
  });
});
