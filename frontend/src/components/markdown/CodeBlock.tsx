import { useState, useCallback, useMemo, memo } from 'react';
import hljs from 'highlight.js/lib/core';
import bash from 'highlight.js/lib/languages/bash';
import python from 'highlight.js/lib/languages/python';
import json from 'highlight.js/lib/languages/json';
import javascript from 'highlight.js/lib/languages/javascript';
import typescript from 'highlight.js/lib/languages/typescript';
import xml from 'highlight.js/lib/languages/xml';
import css from 'highlight.js/lib/languages/css';
import sql from 'highlight.js/lib/languages/sql';
import yaml from 'highlight.js/lib/languages/yaml';
import markdown from 'highlight.js/lib/languages/markdown';
import plaintext from 'highlight.js/lib/languages/plaintext';

// Register languages
hljs.registerLanguage('bash', bash);
hljs.registerLanguage('python', python);
hljs.registerLanguage('json', json);
hljs.registerLanguage('javascript', javascript);
hljs.registerLanguage('js', javascript);
hljs.registerLanguage('typescript', typescript);
hljs.registerLanguage('ts', typescript);
hljs.registerLanguage('html', xml);
hljs.registerLanguage('xml', xml);
hljs.registerLanguage('css', css);
hljs.registerLanguage('sql', sql);
hljs.registerLanguage('yaml', yaml);
hljs.registerLanguage('yml', yaml);
hljs.registerLanguage('markdown', markdown);
hljs.registerLanguage('md', markdown);
hljs.registerLanguage('plaintext', plaintext);
hljs.registerLanguage('text', plaintext);

interface CodeBlockProps {
  language?: string;
  code: string;
  /** Max visible lines before collapsing; 0 = never collapse */
  maxLines?: number;
}

const COPY_ICON = (
  <svg className="w-3.5 h-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <rect x="9" y="9" width="13" height="13" rx="2" ry="2" />
    <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" />
  </svg>
);

const CHECK_ICON = (
  <svg className="w-3.5 h-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round">
    <polyline points="20 6 9 17 4 12" />
  </svg>
);

const CHEVRON_ICON = (
  <svg className="w-3.5 h-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <polyline points="6 9 12 15 18 9" />
  </svg>
);

/** Above this size, skip hljs and just escape — highlighting hundreds of KB
    synchronously janks the UI. */
const HIGHLIGHT_MAX_CHARS = 50_000;

function escapeHtml(text: string): string {
  return text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

function CodeBlock({ language, code, maxLines = 30 }: CodeBlockProps) {
  const [copied, setCopied] = useState(false);
  const [collapsed, setCollapsed] = useState(true);

  const normalizedLang = (language || '').toLowerCase().trim();
  const displayLang = normalizedLang || 'text';

  const lines = code.split('\n');
  const lineCount = lines.length;
  const shouldCollapse = maxLines > 0 && lineCount > maxLines;

  const handleCopy = useCallback(async () => {
    try {
      await navigator.clipboard.writeText(code);
    } catch {
      // Fallback for non-secure contexts
      const ta = document.createElement('textarea');
      ta.value = code;
      ta.style.position = 'fixed';
      ta.style.left = '-9999px';
      document.body.appendChild(ta);
      ta.select();
      document.execCommand('copy');
      document.body.removeChild(ta);
    }
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  }, [code]);

  const displayCode = shouldCollapse && collapsed
    ? lines.slice(0, maxLines).join('\n')
    : code;

  // Highlight only what is displayed — the previous version also highlighted
  // the full code while collapsed, doing the expensive pass twice per token
  // during streaming.
  const displayHighlighted = useMemo(() => {
    if (!displayCode.trim()) return '';
    if (displayCode.length > HIGHLIGHT_MAX_CHARS) return escapeHtml(displayCode);
    try {
      if (normalizedLang && hljs.getLanguage(normalizedLang)) {
        return hljs.highlight(displayCode, { language: normalizedLang }).value;
      }
      return hljs.highlightAuto(displayCode).value;
    } catch {
      return escapeHtml(displayCode);
    }
  }, [displayCode, normalizedLang]);

  return (
    <div className="group/code relative my-4 rounded-xl overflow-hidden bg-wash/70">
      {/* Toolbar */}
      <div className="flex items-center justify-between pl-4 pr-2 pt-2 -mb-1.5">
        <span className="text-xs text-ink3 select-none">
          {displayLang}
        </span>
        <div className="flex items-center gap-1">
          {lineCount > 0 && (
            <span className="text-xs text-ink4 num select-none mr-1 opacity-0 group-hover/code:opacity-100 transition-opacity">
              {lineCount} 行
            </span>
          )}
          <button
            onClick={handleCopy}
            className="flex items-center gap-1 h-7 px-2 rounded-md text-xs text-ink3 hover:text-ink hover:bg-wash2 transition-colors"
            title="复制代码"
          >
            {copied ? (
              <>
                <span className="text-ok">{CHECK_ICON}</span>
                <span className="text-ok">已复制</span>
              </>
            ) : (
              <>
                {COPY_ICON}
                <span>复制</span>
              </>
            )}
          </button>
        </div>
      </div>

      {/* Code — the pre itself scrolls. It must NOT be overflow-hidden: a
          block-level pre sizes to its container, so hidden clips long lines at
          the pre's own box and no ancestor ever sees the overflow — the line
          is just unreachable. */}
      <pre className="scrollbar-thin m-0 px-4 py-3 text-[13px] leading-relaxed bg-transparent overflow-x-auto">
        <code
          className={`hljs language-${displayLang}`}
          dangerouslySetInnerHTML={{ __html: displayHighlighted }}
        />
      </pre>

      {/* Collapse toggle */}
      {shouldCollapse && (
        <button
          onClick={() => setCollapsed(c => !c)}
          className="w-full flex items-center justify-center gap-1.5 px-3 py-2 text-xs text-ink2 hover:text-ink hover:bg-wash border-t border-line transition-colors"
        >
          <span className={`inline-block transition-transform duration-200 ${collapsed ? '' : 'rotate-180'}`}>
            {CHEVRON_ICON}
          </span>
          {collapsed ? `展开全部 (${lineCount} 行)` : '收起'}
        </button>
      )}
    </div>
  );
}

export default memo(CodeBlock);
