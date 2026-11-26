/**
 * Right-side workspace panel: browsable tree of the sandbox filesystem.
 *
 * Data source: `workspace_update` SSE while a turn runs (live), or the
 * conversation's snapshot manifest on load. Files with an OSS URL (outputs/
 * deliverables, uploads) preview and download through the normal card path;
 * everything else is served on demand from the latest workspace snapshot via
 * /api/workspace-file — those endpoints need auth headers, so downloads go
 * fetch → blob rather than plain anchors.
 */
import { useMemo, useState, useCallback } from 'react';
import { resultFiles } from '../../utils/fileRefs';
import { useChatStore, apiHeaders } from '../../store/chatStore';
import { useResizablePanel, ResizeHandle } from '../../hooks/useResizablePanel';
import {
  ChevronRightIcon, DownloadIcon, FileTypeIcon, FolderIcon, FolderOpenIcon,
  GitBranchIcon, LoaderIcon, XIcon, AlertTriangleIcon, CopyIcon, CheckIcon,
} from '../icons';
import { saveBlob } from '../../utils/download';
import { isLoopbackHost } from '../../utils/thisMachine';
import { useJavisStore } from '../../store/javisStore';
import { JavisTaskOutputs } from '../javis/JavisFiles';

interface TreeFile {
  name: string;
  path: string;
  size: number | null;
}

interface TreeDir {
  name: string;
  path: string; // '' for root
  dirs: TreeDir[];
  files: TreeFile[];
  fileCount: number; // recursive
  size: number;      // recursive
}

// outputs/ (deliverables), upload/ (user inputs) and from_javis/ (what Javis
// handed this task) sort before everything else
const DIR_RANK: Record<string, number> = { outputs: 0, upload: 1, from_javis: 2 };
const dirRank = (name: string) => DIR_RANK[name] ?? 3;

function buildTree(files: Record<string, [number, number] | null>): TreeDir {
  const root: TreeDir = { name: '', path: '', dirs: [], files: [], fileCount: 0, size: 0 };
  const dirMap = new Map<string, TreeDir>([['', root]]);

  const ensureDir = (path: string): TreeDir => {
    const existing = dirMap.get(path);
    if (existing) return existing;
    const idx = path.lastIndexOf('/');
    const parent = ensureDir(idx === -1 ? '' : path.slice(0, idx));
    const dir: TreeDir = { name: path.slice(idx + 1), path, dirs: [], files: [], fileCount: 0, size: 0 };
    parent.dirs.push(dir);
    dirMap.set(path, dir);
    return dir;
  };

  for (const [path, meta] of Object.entries(files)) {
    const idx = path.lastIndexOf('/');
    const dir = ensureDir(idx === -1 ? '' : path.slice(0, idx));
    dir.files.push({ name: path.slice(idx + 1), path, size: meta ? meta[1] : null });
  }

  const finalize = (d: TreeDir): void => {
    d.dirs.sort((a, b) => dirRank(a.name) - dirRank(b.name) || a.name.localeCompare(b.name));
    d.files.sort((a, b) => a.name.localeCompare(b.name));
    d.fileCount = d.files.length;
    d.size = d.files.reduce((s, f) => s + (f.size ?? 0), 0);
    for (const child of d.dirs) {
      finalize(child);
      d.fileCount += child.fileCount;
      d.size += child.size;
    }
  };
  finalize(root);
  return root;
}

function fmtSize(n: number): string {
  if (n >= 1024 ** 3) return `${(n / 1024 ** 3).toFixed(1)} GB`;
  if (n >= 1024 ** 2) return `${(n / 1024 ** 2).toFixed(1)} MB`;
  if (n >= 1024) return `${Math.round(n / 1024)} KB`;
  return `${n} B`;
}

function FileRow({ file, depth, onOpen, onDownload }: {
  file: TreeFile;
  depth: number;
  onOpen: (f: TreeFile) => void;
  onDownload: (f: TreeFile, e: React.MouseEvent) => void;
}) {
  return (
    <div
      onClick={() => onOpen(file)}
      className="group flex items-center gap-1.5 pr-2 py-1.5 rounded-lg cursor-pointer hover:bg-wash transition-colors"
      style={{ paddingLeft: depth * 14 + 26 }}
    >
      <FileTypeIcon name={file.name} className="w-4 h-4 flex-shrink-0" />
      <span className="text-[13px] text-ink2 truncate flex-1">{file.name}</span>
      {file.size != null && (
        <span className="text-xs text-ink3 flex-shrink-0 num">{fmtSize(file.size)}</span>
      )}
      <button
        onClick={(e) => onDownload(file, e)}
        className="opacity-0 group-hover:opacity-100 p-1 rounded text-ink3 hover:text-ink transition-all flex-shrink-0"
        title="下载"
        aria-label={`下载 ${file.name}`}
      >
        <DownloadIcon className="w-3.5 h-3.5" />
      </button>
    </div>
  );
}

function DirNode({ dir, depth, expanded, toggle, gitRepos, onOpen, onDownload }: {
  dir: TreeDir;
  depth: number;
  expanded: Set<string>;
  toggle: (path: string) => void;
  gitRepos: string[];
  onOpen: (f: TreeFile) => void;
  onDownload: (f: TreeFile, e: React.MouseEvent) => void;
}) {
  const isOpen = expanded.has(dir.path);
  const isRepo = gitRepos.includes(dir.path);
  return (
    <div>
      <div
        onClick={() => toggle(dir.path)}
        className="flex items-center gap-1.5 pr-2 py-1.5 rounded-lg cursor-pointer hover:bg-wash select-none transition-colors"
        style={{ paddingLeft: depth * 14 + 8 }}
      >
        <ChevronRightIcon className={`w-3.5 h-3.5 text-ink3 transition-transform flex-shrink-0 ${isOpen ? 'rotate-90' : ''}`} />
        {isOpen
          ? <FolderOpenIcon className="w-4 h-4 text-ink2 flex-shrink-0" />
          : <FolderIcon className="w-4 h-4 text-ink3 flex-shrink-0" />}
        <span className="text-[13px] font-medium text-ink truncate">{dir.name}</span>
        {isRepo && (
          <span className="flex items-center gap-0.5 px-1.5 py-px text-ink3 text-xs flex-shrink-0">
            <GitBranchIcon className="w-2.5 h-2.5" />git
          </span>
        )}
        <span className="ml-auto text-xs text-ink3 num flex-shrink-0">{dir.fileCount}</span>
      </div>
      {isOpen && (
        <div>
          {dir.dirs.map(d => (
            <DirNode key={d.path} dir={d} depth={depth + 1} expanded={expanded} toggle={toggle}
              gitRepos={gitRepos} onOpen={onOpen} onDownload={onDownload} />
          ))}
          {dir.files.map(f => (
            <FileRow key={f.path} file={f} depth={depth + 1} onOpen={onOpen} onDownload={onDownload} />
          ))}
        </div>
      )}
    </div>
  );
}

export default function WorkspacePanel({ hidden = false }: { hidden?: boolean }) {
  const workspace = useChatStore(s => s.workspace);
  const allFiles = useChatStore(s => s.files);
  // Uploads' URLs are private-bucket identifiers, not links: they (like every
  // non-deliverable) are served from the snapshot by /workspace-file.
  const files = useMemo(() => resultFiles(allFiles), [allFiles]);
  const convId = useChatStore(s => s.currentConversationId);
  const isStreaming = useChatStore(s => s.isStreaming);
  // The last turn answered but its snapshot still uploads: files outside
  // outputs/ are served from that snapshot, so they are not previewable yet.
  const saving = useChatStore(s => !!s.currentConversationId && s.workspaceSaving === s.currentConversationId);
  const openPreview = useChatStore(s => s.openPreview);
  const closeWorkspace = useChatStore(s => s.closeWorkspace);
  // The docker backend's workspace is a directory on this machine: no
  // snapshots, every file readable while the turn runs. The panel's wording
  // follows the backend actually in use (DRA_SANDBOX_BACKEND), and only there
  // does it show the directory, to open the files in one's own editor.
  const local = useChatStore(s => s.sandboxBackend === 'docker');
  const workspaceRoot = useChatStore(s => s.workspaceRoot);
  const localDir = local && workspaceRoot && convId ? `${workspaceRoot.replace(/\/+$/, '')}/${convId}` : null;
  // On the machine running the backend the folder itself is the better way
  // in (all files, any editor), so the footer's main action opens it in the
  // file manager and the zip becomes secondary. From another device (a phone
  // on the LAN) there is no folder to open: the zip stays the action.
  const opener = useChatStore(s => (s.sandboxBackend === 'docker' ? s.workspaceOpener : null));
  const canOpenDir = !!opener && !!convId && isLoopbackHost(window.location.hostname);
  const openLabel = opener === 'finder' ? '在访达中打开' : '打开工作区目录';
  const [openState, setOpenState] = useState<'idle' | 'working' | 'failed'>('idle');
  const [pathCopied, setPathCopied] = useState(false);
  const copyPath = useCallback(async () => {
    if (!localDir) return;
    try {
      await navigator.clipboard.writeText(localDir);
      setPathCopied(true);
      setTimeout(() => setPathCopied(false), 1500);
    } catch { /* no clipboard (plain-http LAN address): the path is selectable */ }
  }, [localDir]);

  const [expanded, setExpanded] = useState<Set<string>>(() => new Set(['outputs']));
  const [zipState, setZipState] = useState<'idle' | 'working' | 'failed'>('idle');
  const { widthStyle, handleProps } = useResizablePanel({
    storageKey: 'dra-panel-width-workspace',
    defaultWidth: 380,
    minWidth: 300,
    maxWidth: 640,
  });

  // The Javis main line: its `tasks/` holds only `dra-task get` reading
  // copies; the tasks' originals are listed above the tree (JavisTaskOutputs,
  // javis.md §P3.19), so the copies never pass for deliverables.
  const isMainline = useJavisStore(s => !!s.mainlineId && s.mainlineId === convId);
  const tree = useMemo(() => {
    if (!workspace) return null;
    if (!isMainline) return buildTree(workspace.files);
    return buildTree(Object.fromEntries(Object.entries(workspace.files).filter(([p]) => !p.startsWith('tasks/'))));
  }, [workspace, isMainline]);
  const gitRepos = workspace?.git_repos?.filter(Boolean) ?? [];
  // Too many files: the backend lists only the most recently modified ones
  // (workspace_list_max_files). Say so, or a missing file looks deleted.
  const truncated = !!workspace?.files_truncated;
  const filesTotal = workspace?.files_total ?? null;
  // The cut listing's own sum would understate the size: the backend's.
  const filesSize = workspace?.files_size ?? null;

  const toggle = useCallback((path: string) => {
    setExpanded(prev => {
      const next = new Set(prev);
      if (next.has(path)) next.delete(path); else next.add(path);
      return next;
    });
  }, []);

  const handleOpen = useCallback((f: TreeFile) => {
    // Deliverables already live on OSS; everything else is extracted
    // from the latest snapshot by the backend (FilePreview handles /api/ URLs
    // with auth headers + blob resolution).
    const oss = files[f.path];
    if (oss) {
      openPreview(f.path, oss);
    } else if (convId) {
      openPreview(f.path, `/api/workspace-file/${convId}?path=${encodeURIComponent(f.path)}`);
    }
  }, [files, convId, openPreview]);

  const handleDownload = useCallback(async (f: TreeFile, e: React.MouseEvent) => {
    e.stopPropagation();
    const oss = files[f.path];
    if (oss) {
      const a = document.createElement('a');
      a.href = oss;
      a.download = f.name;
      a.target = '_blank';
      a.rel = 'noopener noreferrer';
      a.click();
      return;
    }
    if (!convId) return;
    try {
      const res = await fetch(
        `/api/workspace-file/${convId}?path=${encodeURIComponent(f.path)}&download=1`,
        { headers: apiHeaders() },
      );
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      saveBlob(await res.blob(), f.name);
    } catch (err) {
      console.error('Workspace file download failed:', err);
    }
  }, [files, convId]);

  const handleArchive = useCallback(async () => {
    if (!convId || zipState === 'working') return;
    setZipState('working');
    try {
      const res = await fetch(`/api/workspace-archive/${convId}`, { headers: apiHeaders() });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      saveBlob(await res.blob(), 'workspace.zip');
      setZipState('idle');
    } catch (err) {
      console.error('Workspace archive download failed:', err);
      setZipState('failed');
      setTimeout(() => setZipState('idle'), 3000);
    }
  }, [convId, zipState]);

  const handleOpenDir = useCallback(async () => {
    if (!convId || openState === 'working') return;
    setOpenState('working');
    try {
      const res = await fetch(`/api/workspace-open/${convId}`, { method: 'POST', headers: apiHeaders() });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      setOpenState('idle');
    } catch (err) {
      console.error('Opening the workspace folder failed:', err);
      setOpenState('failed');
      setTimeout(() => setOpenState('idle'), 3000);
    }
  }, [convId, openState]);

  return (
    // `hidden` (not unmount) while a FilePreview is open — unmounting would
    // reset the tree's expansion state on every preview round-trip.
    <div
      className={`${hidden ? 'hidden' : 'flex'} fixed inset-0 z-40 w-full bg-page flex-col h-full
                  lg:relative lg:flex-shrink-0 lg:border-l lg:border-line`}
      style={widthStyle}
    >
      <ResizeHandle {...handleProps} />

      {/* Header */}
      <div className="flex items-center justify-between pl-4 pr-2 h-[52px] border-b border-line flex-shrink-0">
        <div className="flex items-center gap-2 min-w-0">
          <span className="text-sm font-semibold text-ink">工作区</span>
          {tree && tree.fileCount > 0 && (
            <span className="text-xs text-ink3 truncate">
              {truncated
                ? (filesTotal != null
                    ? `共 ${filesTotal} 个文件${filesSize ? ` · ${fmtSize(filesSize)}` : ''} · 列出 ${tree.fileCount} 个`
                    : `列出 ${tree.fileCount} 个文件`)
                : `${tree.fileCount} 个文件${tree.size > 0 ? ` · ${fmtSize(tree.size)}` : ''}`}
            </span>
          )}
        </div>
        <button
          onClick={closeWorkspace}
          className="icon-btn"
          title="关闭工作区"
        >
          <XIcon className="w-4 h-4" />
        </button>
      </div>

      {/* The docker backend's workspace directory on this machine */}
      {localDir && (
        <div className="flex items-center gap-2 px-4 py-1.5 border-b border-line flex-shrink-0 text-xs">
          <span className="flex-shrink-0 text-ink3">本机目录</span>
          <span className="flex-1 min-w-0 truncate font-mono text-ink2 select-all" title={localDir} dir="rtl">
            {/* rtl: a long path truncates at its start, keeping the conversation id */}
            <bdi>{localDir}</bdi>
          </span>
          <button onClick={copyPath} title="复制目录路径" aria-label="复制目录路径"
                  className="flex-shrink-0 w-6 h-6 flex items-center justify-center rounded text-ink3 hover:text-ink2 hover:bg-wash transition-colors">
            {pathCopied ? <CheckIcon className="w-3.5 h-3.5 text-ok" /> : <CopyIcon className="w-3.5 h-3.5" />}
          </button>
        </div>
      )}

      {/* Listing cut to the newest files */}
      {truncated && tree && tree.fileCount > 0 && (
        <div className="px-4 py-2 text-xs text-ink2 bg-wash border-b border-line flex-shrink-0">
          文件较多，这里只列出最近修改的 {tree.fileCount} 个。
          {canOpenDir
            ? `全部文件请点下方「${openLabel}」查看。`
            : localDir ? '全部文件见上方本机目录，或下载整个工作区 (zip)。' : '全部文件请下载整个工作区 (zip)。'}
        </div>
      )}

      {/* Streaming hint */}
      {isStreaming && (
        <div className="px-4 py-2 text-xs text-ink2 bg-wash flex-shrink-0">
          {local
            ? '任务进行中，目录实时更新'
            : '任务进行中，目录实时更新 · outputs/ 以外的文件在本轮结束后才可预览'}
        </div>
      )}
      {!isStreaming && saving && (
        <div className="px-4 py-2 text-xs text-ink2 bg-wash flex-shrink-0">
          正在保存本轮工作区 · outputs/ 以外的文件保存完成后即可预览
        </div>
      )}

      {/* Tree */}
      <div className="flex-1 overflow-y-auto px-2 py-2">
        {isMainline && <JavisTaskOutputs />}
        {!tree || tree.fileCount === 0 ? (
          <div className="flex flex-col items-center justify-center h-full gap-3 text-ink3">
            <FolderIcon className="w-10 h-10 opacity-40" />
            <span className="text-sm">本对话暂无工作区文件</span>
          </div>
        ) : (
          <>
            {tree.dirs.map(d => (
              <DirNode key={d.path} dir={d} depth={0} expanded={expanded} toggle={toggle}
                gitRepos={gitRepos} onOpen={handleOpen} onDownload={handleDownload} />
            ))}
            {tree.files.map(f => (
              <FileRow key={f.path} file={f} depth={0} onOpen={handleOpen} onDownload={handleDownload} />
            ))}
          </>
        )}
      </div>

      {/* Footer: open the folder (same machine, docker), else the zip */}
      {tree && tree.fileCount > 0 && canOpenDir && (
        <div className="flex gap-2 px-3 py-3 border-t border-line flex-shrink-0">
          <button
            onClick={handleOpenDir}
            disabled={openState === 'working'}
            title="用这台电脑的文件管理器打开工作区目录"
            className={`flex-1 min-w-0 flex items-center justify-center gap-2 h-10 rounded-lg border text-[13px] font-medium transition-colors
              ${openState === 'failed'
                ? 'border-bad/30 bg-bad-wash text-bad'
                : 'border-line2 text-ink hover:bg-wash'}
              ${openState === 'working' ? 'opacity-60 cursor-wait' : ''}`}
          >
            {openState === 'failed'
              ? (<><AlertTriangleIcon className="w-4 h-4" />打不开目录</>)
              : openState === 'working'
                ? (<><LoaderIcon className="w-4 h-4 animate-spin" />正在打开…</>)
                : (<><FolderOpenIcon className="w-4 h-4" />{openLabel}</>)}
          </button>
          <button
            onClick={handleArchive}
            disabled={zipState === 'working'}
            title={zipState === 'failed' ? '下载失败，请稍后重试' : '下载整个工作区 (zip)'}
            aria-label="下载整个工作区 (zip)"
            className={`hit flex-shrink-0 w-11 flex items-center justify-center rounded-lg border transition-colors
              ${zipState === 'failed'
                ? 'border-bad/30 text-bad'
                : 'border-line text-ink3 hover:text-ink hover:bg-wash'}
              ${zipState === 'working' ? 'opacity-60 cursor-wait' : ''}`}
          >
            {zipState === 'failed'
              ? <AlertTriangleIcon className="w-4 h-4" />
              : zipState === 'working'
                ? <LoaderIcon className="w-4 h-4 animate-spin" />
                : <DownloadIcon className="w-4 h-4" />}
          </button>
        </div>
      )}
      {tree && tree.fileCount > 0 && !canOpenDir && (
        <div className="px-3 py-3 border-t border-line flex-shrink-0">
          <button
            onClick={handleArchive}
            disabled={zipState === 'working'}
            title={local ? '把工作区目录里现在的全部文件打包下载' : '下载最近一次快照的完整工作区压缩包'}
            className={`w-full flex items-center justify-center gap-2 h-10 rounded-lg border text-[13px] font-medium transition-colors
              ${zipState === 'failed'
                ? 'border-bad/30 bg-bad-wash text-bad'
                : 'border-line2 text-ink hover:bg-wash'}
              ${zipState === 'working' ? 'opacity-60 cursor-wait' : ''}`}
          >
            {zipState === 'failed'
              ? (<><AlertTriangleIcon className="w-4 h-4" />{local ? '下载失败，请稍后重试' : '下载失败（快照可能尚未生成）'}</>)
              : zipState === 'working'
                ? (<><LoaderIcon className="w-4 h-4 animate-spin" />打包中…</>)
                : (<><DownloadIcon className="w-4 h-4" />下载整个工作区 (zip)</>)}
          </button>
        </div>
      )}
    </div>
  );
}
