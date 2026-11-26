import { useState, useEffect, useMemo, type ReactNode } from 'react';
import { apiHeaders, useChatStore } from '../../store/chatStore';
import { extOf } from '../../types';
import { useResizablePanel, ResizeHandle } from '../../hooks/useResizablePanel';
import MarkdownContent from '../markdown/MarkdownContent';
import { FileTypeIcon, XIcon } from '../icons';
import { FileRefContext, type FileResolver } from '../../utils/fileRefs';
import { HTML_PREVIEW_SANDBOX, fencedCode, prepareHtmlPreview, resolverFrom } from '../../utils/filePreview';

interface FilePreviewProps {
  file: { name: string; url: string };
  onClose: () => void;
  /** Extra header actions (e.g. 加入项目) — placed before the window controls. */
  actions?: ReactNode;
  /** The conversation's files, so a Markdown file's `![](fig.png)` shows the
      image beside it. Absent outside a conversation (the project page). */
  resolveFile?: FileResolver | null;
}

const IMAGE_EXTS = new Set(['.png', '.jpg', '.jpeg', '.gif', '.webp', '.svg', '.bmp']);
const PLAIN_EXTS = new Set(['.txt', '.csv', '.tsv', '.jsonl', '.log', '.env', '.gitignore']);
const CODE_EXTS = new Set([
  '.py', '.json', '.xml', '.yaml', '.yml', '.toml', '.ini', '.cfg', '.conf',
  '.sh', '.bash', '.zsh', '.js', '.ts', '.jsx', '.tsx',
  '.css', '.scss', '.less', '.sql', '.r',
  '.java', '.c', '.cpp', '.h', '.hpp', '.rs', '.go', '.rb', '.php',
  '.swift', '.kt',
]);
const HTML_EXTS = new Set(['.html', '.htm']);
const TEXT_EXTS = new Set(['.md', ...HTML_EXTS, ...PLAIN_EXTS, ...CODE_EXTS]);

function getLanguage(filename: string): string {
  const ext = extOf(filename);
  const m: Record<string, string> = {
    '.py': 'python', '.json': 'json', '.xml': 'xml',
    '.yaml': 'yaml', '.yml': 'yaml', '.toml': 'toml',
    '.sh': 'bash', '.bash': 'bash', '.zsh': 'bash',
    '.js': 'javascript', '.ts': 'typescript', '.jsx': 'jsx', '.tsx': 'tsx',
    '.css': 'css', '.scss': 'scss', '.less': 'less',
    '.sql': 'sql', '.r': 'r', '.java': 'java', '.c': 'c', '.cpp': 'cpp',
    '.h': 'cpp', '.hpp': 'cpp', '.rs': 'rust', '.go': 'go',
    '.rb': 'ruby', '.php': 'php', '.swift': 'swift', '.kt': 'kotlin',
    '.md': 'markdown', '.html': 'html', '.htm': 'html',
  };
  return m[ext] || '';
}

const escapeAttr = (t: string) =>
  t.replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;').replace(/>/g, '&gt;');

/**
 * Open agent-generated HTML in a new tab WITHOUT giving it our origin.
 *
 * A blob: URL inherits the origin of the page that created it, so opening the
 * report's own HTML as a blob ran its <script> as this app — able to read the
 * JWT from localStorage and call every API as the user (and the HTML is
 * shaped by web pages the agent read, i.e. prompt-injectable). Instead the
 * blob is a script-free shell whose only content is a sandboxed iframe
 * (no allow-same-origin → opaque origin), exactly like the inline preview.
 * Still a blob, not the OSS link: OSS may serve HTML as an attachment.
 * No CSP meta in the shell: a srcdoc iframe inherits its parent's CSP, which
 * would block the report's own scripts.
 */
function openHtmlSandboxed(html: string, title: string) {
  const shell = `<!DOCTYPE html><html><head><meta charset="utf-8"><title>${escapeAttr(title)}</title>`
    + '<style>html,body{margin:0;height:100%}iframe{border:0;width:100%;height:100%;display:block}</style>'
    + `</head><body><iframe sandbox="${HTML_PREVIEW_SANDBOX}" srcdoc="${escapeAttr(prepareHtmlPreview(html))}"></iframe></body></html>`;
  const url = URL.createObjectURL(new Blob([shell], { type: 'text/html' }));
  window.open(url, '_blank', 'noopener');
  setTimeout(() => URL.revokeObjectURL(url), 60_000);
}

export default function FilePreview({ file, onClose, actions, resolveFile }: FilePreviewProps) {
  const [textContent, setTextContent] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [htmlViewSource, setHtmlViewSource] = useState(false);
  // Internal endpoints (/api/workspace-file) need auth headers, which plain
  // <img src> / <a href> can't send — fetch once as a blob and use object URLs.
  const [blobUrl, setBlobUrl] = useState<string | null>(null);
  // Inline split-screen only at lg: at md widths (768–1024) sidebar + panel
  // left the chat area ~30px wide, so tablets get the overlay instead.
  const { widthStyle, handleProps } = useResizablePanel({
    storageKey: 'dra-panel-width-preview',
    defaultWidth: 480,
    minWidth: 360,
    maxWidth: 640,
  });
  // HTML reports are the agent's flagship deliverable — 640px is too tight for
  // them, so the panel can expand to a full-screen overlay.
  const [maximized, setMaximized] = useState(false);

  const ext = extOf(file.name);
  const isImage = IMAGE_EXTS.has(ext);
  const isPdf = ext === '.pdf';
  const isText = TEXT_EXTS.has(ext);
  const isHtml = HTML_EXTS.has(ext);
  const isMd = ext === '.md';
  const isPlain = PLAIN_EXTS.has(ext);
  const isCode = CODE_EXTS.has(ext);
  const isInternal = file.url.startsWith('/api/');
  // A workspace file the server does not have: on e2b it is not in the
  // latest snapshot yet (it comes with the turn's end); the docker backend
  // reads the directory itself, so there the file is simply gone.
  const local = useChatStore(s => s.sandboxBackend === 'docker');
  const notFoundText = !file.url.startsWith('/api/workspace-file/')
    ? '文件不存在'
    : local ? '文件不存在，可能已被删除或移动' : '该文件尚未进入快照，本轮任务结束后即可预览';

  useEffect(() => {
    let objectUrl: string | null = null;
    let cancelled = false;
    setTextContent(null);
    setError(null);
    setBlobUrl(null);
    setHtmlViewSource(false);
    // A cancelled fetch never clears its own 加载中: an image opened while a
    // text file was still loading kept the indicator under it for good.
    setLoading(false);

    if (isInternal) {
      // One fetch serves everything: text render, media src, download href.
      setLoading(true);
      fetch(file.url, { headers: apiHeaders() })
        .then(async res => {
          if (!res.ok) {
            throw new Error(res.status === 404
              ? notFoundText
              : res.status === 409
                ? '工作区正在保存，请稍后再试'
                : `HTTP ${res.status}`);
          }
          const blob = await res.blob();
          if (cancelled) return;
          objectUrl = URL.createObjectURL(blob);
          setBlobUrl(objectUrl);
          if (isText) setTextContent(await blob.text());
          setLoading(false);
        })
        .catch(err => {
          if (cancelled) return;
          setError(err.message);
          setLoading(false);
        });
    } else if (isText) {
      setLoading(true);
      fetch(`/api/file-content?url=${encodeURIComponent(file.url)}`, { headers: apiHeaders() })
        .then(res => {
          if (!res.ok) throw new Error(`HTTP ${res.status}`);
          return res.text();
        })
        .then(text => {
          if (cancelled) return;
          setTextContent(text);
          setLoading(false);
        })
        .catch(err => {
          if (cancelled) return;
          setError(err.message);
          setLoading(false);
        });
    }

    return () => {
      cancelled = true;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [file.url, isText, isInternal, notFoundText]);

  // What <img>/<iframe>/<a download> can actually load: internal URLs resolve
  // to the fetched blob (null while loading), external ones are used directly.
  const mediaUrl = isInternal ? blobUrl : file.url;
  const downloadName = file.name.split('/').pop() || file.name;

  const htmlDoc = useMemo(
    () => (isHtml && textContent !== null ? prepareHtmlPreview(textContent) : null),
    [isHtml, textContent],
  );
  const mdResolver = useMemo(
    () => (resolveFile ? resolverFrom(resolveFile, file.name) : null),
    [resolveFile, file.name],
  );

  const renderTextContent = () => {
    if (textContent === null) return null;

    // HTML: visual preview in sandboxed iframe (with source toggle)
    if (isHtml) {
      if (htmlViewSource) {
        return (
          <MarkdownContent content={fencedCode(textContent, 'html')} />
        );
      }
      return (
        <iframe
          srcDoc={htmlDoc ?? ''}
          className="w-full flex-1 min-h-[500px] border border-line rounded bg-raised"
          sandbox={HTML_PREVIEW_SANDBOX}
          title={file.name}
        />
      );
    }

    // Markdown: rendered
    if (isMd) {
      return (
        <FileRefContext.Provider value={mdResolver}>
          <MarkdownContent content={textContent} />
        </FileRefContext.Provider>
      );
    }

    // Plain text: no syntax highlighting, just pre
    if (isPlain) {
      return (
        <pre className="text-sm text-ink whitespace-pre-wrap break-words font-mono leading-relaxed">
          {textContent}
        </pre>
      );
    }

    // Code files: syntax highlighted
    if (isCode) {
      return (
        <MarkdownContent content={fencedCode(textContent, getLanguage(file.name))} />
      );
    }

    // Fallback
    return (
      <pre className="text-sm text-ink whitespace-pre-wrap break-words font-mono leading-relaxed">
        {textContent}
      </pre>
    );
  };

  return (
    <div
      className={maximized
        ? 'fixed inset-0 z-50 w-full bg-page flex flex-col h-full'
        : `fixed inset-0 z-50 w-full bg-page flex flex-col h-full
           lg:relative lg:border-l lg:border-line lg:flex-shrink-0`}
      style={maximized ? undefined : widthStyle}
    >
      {/* Resize handle — desktop split-screen only */}
      {!maximized && <ResizeHandle {...handleProps} />}

      {/* Header */}
      <div className="flex items-center justify-between pl-4 pr-2 h-[52px] border-b border-line flex-shrink-0">
        <span className="text-sm font-semibold text-ink truncate mr-2">{file.name}</span>
        <div className="flex items-center gap-2 flex-shrink-0">
          {isHtml && textContent !== null && !error && (
            <>
              <button
                onClick={() => setHtmlViewSource(v => !v)}
                className="btn-line btn-sm"
              >
                {htmlViewSource ? '预览' : '源码'}
              </button>
              <button
                onClick={() => openHtmlSandboxed(textContent, file.name)}
                className="btn-line btn-sm"
                title="在新标签页打开"
              >
                新窗口
              </button>
            </>
          )}
          {actions}
          {/* Maximize toggle — only meaningful in desktop split-screen mode */}
          <button
            onClick={() => setMaximized(m => !m)}
            className="icon-btn hidden lg:inline-flex"
            title={maximized ? '还原' : '最大化'}
          >
            {maximized ? (
              <svg className="w-3.5 h-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                <polyline points="4 14 10 14 10 20" />
                <polyline points="20 10 14 10 14 4" />
                <line x1="14" y1="10" x2="21" y2="3" />
                <line x1="3" y1="21" x2="10" y2="14" />
              </svg>
            ) : (
              <svg className="w-3.5 h-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                <polyline points="15 3 21 3 21 9" />
                <polyline points="9 21 3 21 3 15" />
                <line x1="21" y1="3" x2="14" y2="10" />
                <line x1="3" y1="21" x2="10" y2="14" />
              </svg>
            )}
          </button>
          {/* An internal file downloads from its fetched blob: the bare
              /api URL has no auth header, so before the blob (still
              loading, or the fetch failed) it saved a 401 body. */}
          {mediaUrl ? (
            <a
              href={mediaUrl}
              target="_blank"
              rel="noopener noreferrer"
              download={downloadName}
              className="btn-line btn-sm"
            >
              下载
            </a>
          ) : (
            <span
              aria-disabled="true"
              title={error ? '文件加载失败，无法下载' : '文件加载中…'}
              className="btn-line btn-sm opacity-40 cursor-not-allowed select-none"
            >
              下载
            </span>
          )}
          <button
            onClick={onClose}
            className="icon-btn"
            title="关闭预览"
          >
            <XIcon className="w-[18px] h-[18px]" />
          </button>
        </div>
      </div>

      {/* Content */}
      <div className="flex-1 overflow-auto flex flex-col">
        {isImage && mediaUrl && !error && (
          <div className="flex items-center justify-center min-h-[300px] p-4">
            <img
              src={mediaUrl}
              alt={file.name}
              className="max-w-full h-auto rounded"
            />
          </div>
        )}

        {isPdf && mediaUrl && !error && (
          <iframe
            src={mediaUrl}
            className="w-full h-full min-h-[600px] border-0"
            title={file.name}
          />
        )}

        {loading && (
          <div className="flex items-center justify-center min-h-[200px]">
            <div className="text-sm text-ink3 animate-pulse-dot">加载中...</div>
          </div>
        )}

        {error && (
          <div className="flex flex-col items-center justify-center min-h-[200px] gap-3 p-4">
            <div className="text-sm text-bad">无法加载文件预览</div>
            <div className="text-xs text-ink3">{error}</div>
            {!isInternal && (
              <a
                href={file.url}
                download
                className="px-4 py-2 rounded-lg border border-line2 text-sm text-ink hover:bg-wash transition-colors"
              >
                请下载查看
              </a>
            )}
          </div>
        )}

        {isText && textContent !== null && (
          <div className={isHtml && !htmlViewSource ? "flex-1 min-h-0 flex flex-col" : "w-full max-w-[860px] mx-auto px-5 md:px-8 py-6"}>
            {renderTextContent()}
          </div>
        )}

        {!isImage && !isPdf && !isText && !loading && !error && (
          <div className="flex flex-col items-center justify-center min-h-[300px] gap-4 text-ink3">
            <FileTypeIcon name={file.name} className="w-12 h-12" />
            <div className="text-sm">该格式暂不支持预览</div>
            <a
              href={mediaUrl ?? undefined}
              download={downloadName}
              className="px-4 py-2 rounded-lg border border-line2 text-sm text-ink hover:bg-wash transition-colors"
            >
              下载查看
            </a>
          </div>
        )}
      </div>
    </div>
  );
}
