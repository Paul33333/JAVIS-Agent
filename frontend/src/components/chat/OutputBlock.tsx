/**
 * Output display shared by the tool detail panel and the sub-agent trace
 * view: one stdout / stderr section (long content starts truncated, with
 * 展开全部 / 跳到末尾) and the small copy button.
 */
import { useState, useEffect, useMemo, useCallback, useRef, type Ref } from 'react';
import { copyToClipboard } from '../../types';
import { ArrowDownToLineIcon } from '../icons';

const MAX_INITIAL_DISPLAY = 5000;

/** Truncate with ellipsis at a safe break point */
function truncateAtSafe(text: string, maxLen: number): { truncated: string; isTruncated: boolean } {
  if (text.length <= maxLen) return { truncated: text, isTruncated: false };
  const slice = text.slice(0, maxLen);
  const lastNewline = slice.lastIndexOf('\n');
  const cutPoint = lastNewline > maxLen * 0.5 ? lastNewline : maxLen;
  return { truncated: text.slice(0, cutPoint), isTruncated: true };
}

const COPY_ICON = (
  <svg className="w-3 h-3" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <rect x="9" y="9" width="13" height="13" rx="2" ry="2" />
    <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" />
  </svg>
);
const CHECK_ICON = (
  <svg className="w-3 h-3" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round">
    <polyline points="20 6 9 17 4 12" />
  </svg>
);

export function CopyButton({ text, light }: { text: string; light?: boolean }) {
  const [copied, setCopied] = useState(false);
  const handleCopy = useCallback(async () => {
    await copyToClipboard(text);
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  }, [text]);
  return (
    <button
      onClick={handleCopy}
      className={`flex items-center gap-1 px-1.5 h-7 rounded-md text-xs transition-colors ${
        light
          ? 'text-ink3 hover:text-ink hover:bg-wash2'
          : 'text-ink3 hover:text-ink2 hover:bg-wash2'
      }`}
    >
      {copied ? (
        <span className="text-ok flex items-center gap-1">{CHECK_ICON}已复制</span>
      ) : (
        <span className="flex items-center gap-1">{COPY_ICON}复制</span>
      )}
    </button>
  );
}

/**
 * The command box of a tool step, shared by the tool detail panel and the
 * sub-agent step view so the two cannot drift apart again: the redesign
 * converted the sub-agent copy on its own and left it ink on the solid role
 * (which is ink itself) — its command was invisible in both themes.
 */
export function CommandBlock({ command, maxClass, preRef, empty = '' }: {
  command: string; maxClass: string; preRef?: Ref<HTMLPreElement>; empty?: string;
}) {
  return (
    <div className="flex-shrink-0 rounded-xl overflow-hidden bg-wash" data-command-block>
      <div className="flex items-center justify-between pl-3.5 pr-1.5 pt-1.5">
        <span className="text-xs text-ink3">命令</span>
        <CopyButton text={command} light />
      </div>
      <pre
        ref={preRef}
        className={`m-0 px-3.5 pt-1 pb-3 overflow-y-auto scrollbar-thin text-xs leading-relaxed font-mono text-ink whitespace-pre-wrap break-words ${maxClass}`}
      >
        <span className="text-ink4 select-none">$ </span>
        {command || empty}
      </pre>
    </div>
  );
}

/**
 * One section of the output area (stdout / stderr / raw fallback). Long
 * content starts truncated — dumping hundreds of KB into the DOM at once
 * would jank the panel.
 */
export function OutputBlock({ label, text, tone }: { label: string; text: string; tone: 'default' | 'warn' | 'error' }) {
  const [expanded, setExpanded] = useState(false);
  const { truncated, isTruncated } = useMemo(
    () => truncateAtSafe(text, MAX_INITIAL_DISPLAY),
    [text],
  );
  const display = expanded ? text : truncated;
  const totalLines = useMemo(() => text.split('\n').length, [text]);

  // "Jump to end" expands and scrolls the block's tail into view — the
  // interesting part of a long build/install log is usually the last lines.
  const boxRef = useRef<HTMLDivElement>(null);
  const scrollToEndRef = useRef(false);
  useEffect(() => {
    if (!expanded || !scrollToEndRef.current) return;
    scrollToEndRef.current = false;
    boxRef.current?.scrollIntoView({ block: 'end' });
  }, [expanded]);

  const toneBox = {
    default: 'bg-wash/60',
    warn: 'bg-wash/60',
    error: 'bg-wash/60',
  }[tone];
  const toneLabel = {
    default: 'text-ink3',
    warn: 'text-warn',
    error: 'text-bad',
  }[tone];

  return (
    <div ref={boxRef} className={`rounded-xl overflow-hidden ${toneBox}`}>
      <div className="flex items-center justify-between pl-3.5 pr-1.5 pt-1.5">
        <span className={`text-xs ${toneLabel}`}>{label}</span>
        <CopyButton text={text} />
      </div>
      <pre className="m-0 px-3.5 pt-1 pb-3 text-xs leading-relaxed font-mono text-ink whitespace-pre-wrap break-words">
        {display}
      </pre>
      {isTruncated && (
        <div className="flex items-stretch border-t border-line text-xs">
          <button
            onClick={() => setExpanded(e => !e)}
            className="flex-1 flex items-center justify-center gap-1.5 px-3 py-1.5 text-ink3 hover:text-ink2 hover:bg-wash transition-colors"
          >
            {expanded ? '收起' : '展开全部'} · 共 {totalLines.toLocaleString()} 行
          </button>
          {!expanded && (
            <button
              onClick={() => { scrollToEndRef.current = true; setExpanded(true); }}
              title="展开并跳到输出末尾"
              className="flex items-center justify-center gap-1 px-3 py-1.5 border-l border-line text-ink3 hover:text-ink2 hover:bg-wash transition-colors"
            >
              <ArrowDownToLineIcon className="w-3 h-3" />
              跳到末尾
            </button>
          )}
        </div>
      )}
    </div>
  );
}
