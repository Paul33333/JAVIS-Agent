import { useContext, useState, useCallback } from 'react';
import { useChatStore, apiHeaders } from '../../store/chatStore';
import { PublicViewContext, useOpenFile } from '../../hooks/useOpenFile';
import { FileTypeIcon, DownloadIcon, AlertTriangleIcon } from '../icons';
import AddToProjectButton from '../projects/AddToProject';
import { saveBlob } from '../../utils/download';

interface FileCardsProps {
  files: Record<string, string>;
}

const DIR_PRIORITY: Record<string, number> = {
  'outputs': 1,
  'research': 2,
  'upload': 3,   // user-uploaded inputs
  'data': 4,
  'agents': 6,
  'temp': 7,
  'logs': 8,
};

const DEFAULT_SHOW = 10;

function getPriority(path: string): number {
  // Root-level files (no directory) rank just after research/
  if (!path.includes('/')) return 3;
  const dir = path.split('/')[0];
  // Unknown directories rank after data/
  return DIR_PRIORITY[dir] ?? 5;
}

function sortFiles(files: Record<string, string>): [string, string][] {
  return Object.entries(files).sort(([a], [b]) => {
    const pa = getPriority(a);
    const pb = getPriority(b);
    if (pa !== pb) return pa - pb;
    return a.localeCompare(b);
  });
}

async function downloadAll(files: Record<string, string>) {
  const response = await fetch('/api/download-all', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...apiHeaders() },
    body: JSON.stringify({ files }),
  });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  saveBlob(await response.blob(), 'files.zip');
}

/** A local workspace's file (`/api/workspace-file/…`, the docker sandbox
    backend) needs the auth header a plain <a href> cannot send. */
const isInternalUrl = (url: string) => url.startsWith('/api/');

async function downloadInternal(url: string, name: string) {
  try {
    const res = await fetch(`${url}${url.includes('?') ? '&' : '?'}download=1`, { headers: apiHeaders() });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    saveBlob(await res.blob(), name);
  } catch (err) {
    console.error('File download failed:', err);
  }
}

const TYPE_LABELS: Record<string, string> = {
  md: 'Markdown', pdf: 'PDF', html: 'HTML', htm: 'HTML', txt: '文本', csv: 'CSV',
  xlsx: 'Excel', xls: 'Excel', docx: 'Word', doc: 'Word', pptx: 'PPT', ppt: 'PPT',
  json: 'JSON', py: 'Python', ipynb: 'Notebook', zip: '压缩包', gz: '压缩包', tar: '压缩包',
  png: '图片', jpg: '图片', jpeg: '图片', gif: '图片', webp: '图片', svg: '图片', bmp: '图片',
};
const THUMB_EXTS = new Set(['png', 'jpg', 'jpeg', 'gif', 'webp', 'svg', 'bmp']);

function extOf(name: string): string {
  const base = name.split('/').pop() || name;
  return base.includes('.') ? base.split('.').pop()!.toLowerCase() : '';
}

/** A small thumbnail for an image card, or null. Only URLs the browser can
    load without auth (OSS / data:) — internal /api/ URLs need a header. A
    plain public OSS object is asked for a resized copy (Aliyun image
    processing) so a card never pulls a multi-MB chart; a URL that already
    carries a query (e.g. a signature) is left alone. */
function thumbUrl(name: string, url: string): string | null {
  const ext = extOf(name);
  if (!THUMB_EXTS.has(ext)) return null;
  if (url.startsWith('data:image/')) return url;
  try {
    const u = new URL(url);
    if (u.protocol !== 'https:' && u.protocol !== 'http:') return null;
    if (ext !== 'svg' && u.hostname.endsWith('.aliyuncs.com') && !u.search) {
      return `${url}?x-oss-process=image/resize,m_lfit,w_160,h_160`;
    }
    return url;
  } catch {
    return null;
  }
}

function FileThumb({ name, url }: { name: string; url: string }) {
  const [broken, setBroken] = useState(false);
  const src = broken ? null : thumbUrl(name, url);
  return (
    <span className="flex-shrink-0 w-8 h-8 rounded-md overflow-hidden flex items-center justify-center">
      {src
        ? <img src={src} alt="" loading="lazy" onError={() => setBroken(true)} className="w-full h-full object-cover" />
        : <FileTypeIcon name={name} className="w-5 h-5" />}
    </span>
  );
}

export default function FileCards({ files }: FileCardsProps) {
  const openFile = useOpenFile();
  // On the public page: no zip (the endpoint needs a login), no 存入项目.
  const isPublic = useContext(PublicViewContext);
  // Cards render only for settled messages of the conversation on screen.
  const conversationId = useChatStore(s => s.currentConversationId);
  const [expanded, setExpanded] = useState(false);
  const [zipState, setZipState] = useState<'idle' | 'working' | 'failed'>('idle');

  const handleDownloadAll = useCallback(async () => {
    if (zipState === 'working') return;
    setZipState('working');
    try {
      await downloadAll(files);
      setZipState('idle');
    } catch (err) {
      console.error('Download all failed:', err);
      setZipState('failed');
      setTimeout(() => setZipState('idle'), 3000);
    }
  }, [files, zipState]);

  const sorted = sortFiles(files);
  if (sorted.length === 0) return null;

  const hasMore = sorted.length > DEFAULT_SHOW;
  const visible = expanded || !hasMore ? sorted : sorted.slice(0, DEFAULT_SHOW);
  const hiddenCount = sorted.length - DEFAULT_SHOW;

  return (
    <div className="mt-5">
      {sorted.length > 1 && (
        <div className="flex items-center justify-between mb-1.5 px-0.5">
          <span className="text-xs text-ink3 num">{sorted.length} 个文件</span>
          {!isPublic && <button
            onClick={handleDownloadAll}
            disabled={zipState === 'working'}
            className={`flex items-center gap-1 px-2 py-0.5 rounded-md text-xs transition-colors disabled:cursor-wait
              ${zipState === 'failed'
                ? 'text-bad'
                : 'text-ink2 hover:text-ink hover:bg-wash'}`}
          >
            {zipState === 'failed'
              ? <AlertTriangleIcon className="w-3.5 h-3.5" />
              : <DownloadIcon className="w-3.5 h-3.5" />}
            {zipState === 'failed' ? '打包失败，请重试' : zipState === 'working' ? '打包中…' : '全部下载'}
          </button>}
        </div>
      )}

      <div className="rounded-xl border border-line overflow-hidden divide-y divide-line">
        {visible.map(([name, url]) => {
          const slash = name.lastIndexOf('/');
          const base = name.slice(slash + 1);
          const dir = slash > 0 ? name.slice(0, slash) : '';
          const ext = extOf(name);
          const typeLabel = TYPE_LABELS[ext] || (ext ? ext.toUpperCase() : '文件');
          return (
            <div key={name}
              role="button"
              tabIndex={0}
              title={name}
              onClick={() => openFile(name, url)}
              onKeyDown={e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); openFile(name, url); } }}
              className="group/file flex items-center gap-3 touch:gap-4 pl-3.5 pr-2 h-[52px] cursor-pointer hover:bg-wash transition-colors outline-none focus-visible:bg-wash">
              <FileThumb name={name} url={url} />
              <span className="flex-1 min-w-0">
                <span className="block truncate text-sm font-medium text-ink">{base}</span>
                <span className="block truncate text-xs text-ink3">
                  {typeLabel}{dir ? ` · ${dir}` : ''}
                </span>
              </span>
              {!isPublic && conversationId && (/^https?:\/\//.test(url) || isInternalUrl(url)) && (
                <AddToProjectButton variant="ghost" output={{ conversation_id: conversationId, path: name, url }} />
              )}
              <a href={url} target="_blank" rel="noopener noreferrer" download
                onClick={(e) => {
                  e.stopPropagation();
                  if (isInternalUrl(url)) { e.preventDefault(); void downloadInternal(url, base); }
                }}
                title="下载" aria-label={`下载 ${base}`}
                className="icon-btn hit hover:bg-wash2">
                <DownloadIcon className="w-4 h-4" />
              </a>
            </div>
          );
        })}
      </div>

      {hasMore && !expanded && (
        <button
          onClick={() => setExpanded(true)}
          className="mt-1.5 px-0.5 text-xs text-ink2 hover:text-ink transition-colors">
          展开全部（还有 {hiddenCount} 个文件）
        </button>
      )}
    </div>
  );
}
