import { memo, useContext, useMemo } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import remarkMath from 'remark-math';
import rehypeKatex from 'rehype-katex';
import { escapeNonMathDollars } from '../../utils/mathDollars';
import type { Components } from 'react-markdown';
import 'katex/dist/katex.min.css';
import CodeBlock from './CodeBlock';
import { FileTypeIcon } from '../icons';
import { SourcesContext, normalizeUrl } from '../../utils/sources';
import { Favicon } from '../chat/SourcesBar';
import { FileRefContext } from '../../utils/fileRefs';
import type { FileRef } from '../../utils/fileRefs';
import { PublicViewContext, useOpenFile } from '../../hooks/useOpenFile';
import { useAuthBlobUrl } from '../../hooks/useAuthBlobUrl';

interface MarkdownContentProps {
  content: string;
  /**
   * Render single newlines as hard `<br>` breaks. Used for user-typed messages,
   * whose line breaks are literal — Markdown's default collapses a lone `\n`
   * into a space, which would silently reflow anything a user typed across
   * lines. The LLM's own answers rely on blank-line paragraphs and must NOT get
   * this, so it stays opt-in.
   */
  breaks?: boolean;
}

/**
 * Turn single newlines into Markdown hard breaks (two trailing spaces) while
 * leaving fenced code blocks alone — their newlines are already literal, and a
 * `<br>` inside a code fence would be wrong.
 */
function forceHardBreaks(src: string): string {
  const lines = src.replace(/\r\n/g, '\n').split('\n');
  let inFence = false;
  for (let i = 0; i < lines.length; i++) {
    if (/^\s*(```|~~~)/.test(lines[i])) {
      inFence = !inFence;
      continue;
    }
    if (inFence || lines[i].trim() === '') continue;
    lines[i] = lines[i].replace(/[ \t]+$/, '') + '  ';
  }
  return lines.join('\n');
}

/** Custom table wrapper: adds horizontal scroll on mobile */
function TableWrapper({ children }: { children: React.ReactNode }) {
  return (
    <div className="overflow-x-auto my-4 rounded-lg border border-line bg-raised">
      <table className="!m-0">{children}</table>
    </div>
  );
}

/** Extracts language from className like "language-python" */
function extractLang(className?: string): string {
  if (!className) return '';
  const m = className.match(/language-(\S+)/);
  return m ? m[1] : '';
}

/**
 * Renders citation-style links as badges.
 *
 * Note the bracket-less alternatives: markdown `[1](url)` reaches this component
 * with children === "1", not "[1]" — the bracketed patterns alone never matched
 * anything, so the badge styling was dead code.
 */
function CitationLink({ href, children }: { href?: string; children: React.ReactNode }) {
  const sources = useContext(SourcesContext);
  const resolveFile = useContext(FileRefContext);
  const isPublic = useContext(PublicViewContext);
  // `[报告](outputs/report.html)` / `file:///home/user/…` — a sandbox path,
  // which as a plain href is a broken relative URL on the app's origin.
  const external = !!href && /^(https?:|mailto:)/i.test(href);
  const fileRef = href && !external ? resolveFile?.(href) : null;
  if (fileRef) {
    return <FileRefButton fileRef={fileRef} className="text-accent">{children}</FileRefButton>;
  }
  // A file the reader has no way to get: plain text, not a link into the app.
  if (isPublic && !external) return <span>{children}</span>;
  const text = String(children ?? '').trim();
  const isCitation = /^\[?(?:\d+|(?:来源|ref|source)\s*\d*)\]?$/i.test(text);
  const source = href ? sources.get(normalizeUrl(href)) : undefined;

  const anchor = (
    <a
      href={href}
      target="_blank"
      rel="noopener noreferrer"
      className={
        isCitation
          ? 'inline-flex items-center px-1.5 py-0.5 text-xs font-medium rounded bg-accent-wash text-accent hover:bg-accent/20 no-underline transition-colors'
          : 'text-accent underline underline-offset-2 decoration-accent/40 hover:decoration-accent'
      }
      title={source ? undefined : href}
    >
      {children}
    </a>
  );

  if (!source) return anchor;

  // Hover card with the source's title/domain/snippet, Perplexity-style.
  return (
    <span className="relative inline-block group/cite">
      {anchor}
      <span
        className="pointer-events-none invisible opacity-0 group-hover/cite:visible group-hover/cite:opacity-100
          absolute bottom-full left-1/2 -translate-x-1/2 mb-1.5 z-30 w-72 max-w-[80vw]
          rounded-xl border border-line bg-raised shadow-lg
          px-3.5 py-3 text-left transition-opacity duration-150"
      >
        <span className="flex items-center gap-1.5 mb-1">
          <Favicon host={source.host} size={14} />
          <span className="text-xs text-ink3 truncate">{source.host}</span>
        </span>
        {source.title && (
          <span className="block text-xs font-semibold text-ink leading-snug line-clamp-2">
            {source.title}
          </span>
        )}
        {source.snippet && (
          <span className="block mt-1 text-xs text-ink2 leading-relaxed line-clamp-3">
            {source.snippet}
          </span>
        )}
      </span>
    </span>
  );
}

/** A reference to a workspace file that opens it in the preview panel.
    Dashed underline = "this opens something here", not a web link. */
function FileRefButton({ fileRef, className, children }:
  { fileRef: FileRef; className?: string; children: React.ReactNode }) {
  const openFile = useOpenFile();
  return (
    <button
      type="button"
      onClick={() => openFile(fileRef.path, fileRef.url)}
      className={`${className ?? ''} underline decoration-dashed decoration-1 underline-offset-[3px] hover:decoration-solid cursor-pointer`}
      title={`打开 ${fileRef.path}`}
    >
      {children}
    </button>
  );
}

const INLINE_CODE_CLASS = 'bg-wash text-ink px-1.5 py-0.5 rounded text-[0.9em] font-mono';

/** An inline-code path that names a real file renders as a file chip (icon +
    the text as written), not as red code — it is something to open, and the
    code color read like an error next to prose. */
function InlineCode({ children, ...props }: React.HTMLAttributes<HTMLElement>) {
  const resolveFile = useContext(FileRefContext);
  const openFile = useOpenFile();
  const fileRef = resolveFile && typeof children === 'string' ? resolveFile(children) : null;
  if (fileRef) {
    return (
      <button
        type="button"
        onClick={() => openFile(fileRef.path, fileRef.url)}
        title={`打开 ${fileRef.path}`}
        className="inline-flex items-center gap-1 max-w-full align-baseline mx-0.5 px-1.5 py-px rounded-md border border-line
                   bg-wash text-[0.9em] font-medium text-ink
                   hover:border-accent/50 hover:text-accent transition-colors cursor-pointer"
      >
        <FileTypeIcon name={fileRef.path} className="w-3.5 h-3.5 self-center" />
        <span className="truncate">{children}</span>
      </button>
    );
  }
  return <code className={INLINE_CODE_CLASS} {...props}>{children}</code>;
}

const IMG_CLASS = 'max-w-full h-auto rounded-lg my-3 border border-line';

/**
 * `![总览](outputs/montage.png)` — the agent embeds images by SANDBOX path,
 * which as a plain src is a broken relative URL on the app's origin. Resolved
 * to the file: an OSS URL is used directly; a snapshot-only file is served by
 * /workspace-file, which needs auth headers a bare <img src> can't send, so it
 * is fetched once as a blob (the FilePreview pattern). Click opens the preview.
 */
function WorkspaceImage({ fileRef, alt }: { fileRef: FileRef; alt?: string }) {
  const { src, failed } = useAuthBlobUrl(fileRef.url);
  const openFile = useOpenFile();
  return (
    <button
      type="button"
      onClick={() => openFile(fileRef.path, fileRef.url)}
      className="block cursor-zoom-in"
      title={`打开 ${fileRef.path}`}
    >
      {src ? (
        <img src={src} alt={alt || ''} className={IMG_CLASS} loading="lazy" />
      ) : (
        <span className="inline-block my-3 px-3 py-2 rounded-lg border border-dashed border-line2 text-xs text-ink2">
          {failed ? `图片暂不可用：${fileRef.path}` : `加载图片 ${fileRef.path}…`}
        </span>
      )}
    </button>
  );
}

function MarkdownImage({ src, alt }: { src?: string; alt?: string }) {
  const resolveFile = useContext(FileRefContext);
  const isPublic = useContext(PublicViewContext);
  const absolute = !!src && /^(https?:|data:|blob:)/i.test(src);
  const fileRef = src && !absolute ? resolveFile?.(src) : null;
  if (fileRef) return <WorkspaceImage fileRef={fileRef} alt={alt} />;
  // A sandbox path that isn't a published file: relative, it would hit the app.
  if (isPublic && !absolute) {
    return (
      <span className="inline-block my-3 px-3 py-2 rounded-lg border border-dashed border-line2 text-xs text-ink2">
        图片未随分享公开{alt ? `：${alt}` : ''}
      </span>
    );
  }
  return <img src={src} alt={alt || ''} className={IMG_CLASS} loading="lazy" />;
}

const components: Components = {
  code({ className, children, node: _node, ...props }) {
    // Inline code
    const isInline = !className && String(children).indexOf('\n') === -1;
    if (isInline) {
      return <InlineCode {...props}>{children}</InlineCode>;
    }

    // Block code — use our CodeBlock component
    const lang = extractLang(className);
    const code = String(children).replace(/\n$/, '');
    return <CodeBlock language={lang} code={code} />;
  },

  pre({ children }) {
    // Let the code component handle rendering; don't double-wrap
    return <>{children}</>;
  },

  table({ children }) {
    return <TableWrapper>{children}</TableWrapper>;
  },

  a({ href, children, ...props }) {
    return <CitationLink href={href}>{children}</CitationLink>;
  },

  img({ src, alt }) {
    return <MarkdownImage src={src} alt={alt} />;
  },

  blockquote({ children }) {
    return (
      // First/last child margins dropped: the quote's own padding is the
      // spacing — a one-line quote used to be 64px tall from its <p>'s margins.
      <blockquote className="border-l-[3px] border-accent/30 bg-wash px-4 py-2.5 my-4 rounded-r-lg text-ink2
                             [&>:first-child]:mt-0 [&>:last-child]:mb-0">
        {children}
      </blockquote>
    );
  },

  hr() {
    return <hr className="my-6 border-line" />;
  },
};

function MarkdownContent({ content, breaks = false }: MarkdownContentProps) {
  // Prices must not become formulas (escapeNonMathDollars says why).
  const body = useMemo(
    () => escapeNonMathDollars(breaks ? forceHardBreaks(content) : content),
    [content, breaks],
  );

  if (!body.trim()) return null;

  return (
    <div className="md-body">
      <ReactMarkdown
        remarkPlugins={[remarkGfm, remarkMath]}
        rehypePlugins={[rehypeKatex]}
        components={components}
      >
        {body}
      </ReactMarkdown>
    </div>
  );
}

export default memo(MarkdownContent);
