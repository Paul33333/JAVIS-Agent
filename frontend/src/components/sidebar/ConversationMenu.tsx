import { useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useChatStore } from '../../store/chatStore';
import { useShareStore, exportConversationMarkdown } from '../../store/shareStore';
import { useProjectStore } from '../../store/projectStore';
import {
  PinIcon, Trash2Icon, LoaderIcon, PencilIcon, LinkIcon, DownloadIcon, FolderIcon, FolderOpenIcon,
  FolderInputIcon, ChevronRightIcon, ChevronLeftIcon, CheckIcon, ArchiveIcon, ArchiveRestoreIcon,
  ListChecksIcon,
} from '../icons';
import type { Conversation } from '../../types';
import { useSidebarList } from './listContext';

const MENU_WIDTH = 184;
/** Rough height of the full menu: below the button when it fits, else above. */
const MENU_HEIGHT = 300;

/** The ⋯ menu of a conversation row: rename / pin / archive / move / share /
    export / select / delete (delete confirms in place). Portaled and
    positioned from the button; Escape, an outside click or scrolling the list
    dismiss it (the position is captured at open time), arrow keys move
    between items. */
export default function ConversationMenu({ conv, anchorRef, onClose }: {
  conv: Conversation;
  anchorRef: React.RefObject<HTMLButtonElement>;
  onClose: () => void;
}) {
  const list = useSidebarList();
  const panelRef = useRef<HTMLDivElement>(null);
  const [view, setView] = useState<'menu' | 'confirm' | 'move'>('menu');
  const [exporting, setExporting] = useState(false);
  const [exportError, setExportError] = useState(false);
  const [moveError, setMoveError] = useState<string | null>(null);
  const openShareDialog = useShareStore(s => s.openShareDialog);
  const projects = useProjectStore(s => s.projects);
  const moveToProject = useChatStore(s => s.moveToProject);

  useEffect(() => {
    const onMouseDown = (e: MouseEvent) => {
      const t = e.target as Node;
      // The ⋯ button toggles on its own click; closing here too would reopen it.
      if (panelRef.current?.contains(t) || anchorRef.current?.contains(t)) return;
      onClose();
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') { onClose(); anchorRef.current?.focus(); return; }
      if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
      const items = Array.from(panelRef.current?.querySelectorAll<HTMLElement>('[role="menuitem"]') || []);
      if (!items.length) return;
      e.preventDefault();
      const i = items.indexOf(document.activeElement as HTMLElement);
      items[e.key === 'ArrowDown' ? (i + 1) % items.length : (i - 1 + items.length) % items.length].focus();
    };
    const onScroll = (e: Event) => {
      if (!panelRef.current?.contains(e.target as Node)) onClose();
    };
    document.addEventListener('mousedown', onMouseDown);
    document.addEventListener('keydown', onKeyDown);
    document.addEventListener('scroll', onScroll, true);
    return () => {
      document.removeEventListener('mousedown', onMouseDown);
      document.removeEventListener('keydown', onKeyDown);
      document.removeEventListener('scroll', onScroll, true);
    };
  }, [onClose, anchorRef]);

  useEffect(() => {
    panelRef.current?.querySelector<HTMLElement>('[role="menuitem"]')?.focus();
  }, [view]);

  const rect = anchorRef.current?.getBoundingClientRect();
  if (!rect) return null;
  const below = window.innerHeight - rect.bottom > MENU_HEIGHT;
  const left = Math.min(Math.max(rect.right - MENU_WIDTH, 8), window.innerWidth - MENU_WIDTH - 8);
  const pos = below ? { top: rect.bottom + 4 } : { bottom: window.innerHeight - rect.top + 4 };

  const item = 'w-full flex items-center gap-2.5 px-2.5 py-2 rounded-lg text-[13px] text-left outline-none transition-colors focus:bg-wash hover:bg-wash';
  const title = conv.title || '新对话';

  const doMove = async (projectId: string | null) => {
    if (projectId === (conv.project_id ?? null)) { onClose(); return; }
    setMoveError(null);
    try {
      await moveToProject(conv.id, projectId);
      onClose();
    } catch {
      setMoveError('移动失败，请重试');
    }
  };

  const doExport = async () => {
    setExporting(true);
    setExportError(false);
    try {
      await exportConversationMarkdown(conv.id, title);
      onClose();
    } catch {
      setExportError(true);
      setExporting(false);
    }
  };

  return createPortal(
    <div
      ref={panelRef}
      role="menu"
      aria-label={`「${title}」的操作`}
      className="fixed z-[9999] bg-raised border border-line rounded-xl shadow-xl p-1.5 animate-fade-in-up"
      style={{ left, width: MENU_WIDTH, ...pos }}
      onClick={e => e.stopPropagation()}
    >
      {view === 'menu' ? (
        <>
          <button role="menuitem" className={`${item} text-ink`}
                  onClick={() => { onClose(); list.startEdit(conv); }}>
            <PencilIcon className="w-3.5 h-3.5 text-ink3" />重命名
          </button>
          {!conv.archived && (
            <button role="menuitem" className={`${item} text-ink`}
                    onClick={() => { onClose(); list.togglePin(conv); }}>
              <PinIcon className="w-3.5 h-3.5 text-ink3" filled={conv.pinned} />{conv.pinned ? '取消置顶' : '置顶'}
            </button>
          )}
          <button role="menuitem" className={`${item} text-ink`}
                  onClick={() => setView('move')}>
            <FolderInputIcon className="w-3.5 h-3.5 text-ink3" />
            <span className="flex-1">{conv.project_id ? '移动到其他项目' : '移到项目'}</span>
            <ChevronRightIcon className="w-3 h-3 text-ink4" />
          </button>
          <button role="menuitem" className={`${item} text-ink`}
                  onClick={() => { onClose(); openShareDialog({ conversationId: conv.id, title: conv.title, scope: 'all' }); }}>
            <LinkIcon className="w-3.5 h-3.5 text-ink3" />分享…
          </button>
          <button role="menuitem" className={`${item} ${exportError ? 'text-bad' : 'text-ink'}`}
                  onClick={doExport} disabled={exporting}>
            {exporting
              ? <LoaderIcon className="w-3.5 h-3.5 text-ink3 animate-spin-slow" />
              : <DownloadIcon className="w-3.5 h-3.5 text-ink3" />}
            {exporting ? '导出中…' : exportError ? '导出失败，点击重试' : '导出 Markdown'}
          </button>
          <div className="my-1 border-t border-line" />
          <button role="menuitem" className={`${item} text-ink`}
                  onClick={() => { onClose(); list.toggleSelect(conv.id); }}>
            <ListChecksIcon className="w-3.5 h-3.5 text-ink3" />选择多个
          </button>
          <button role="menuitem" className={`${item} text-ink`}
                  onClick={() => { onClose(); list.setArchived([conv.id], !conv.archived); }}>
            {conv.archived
              ? <><ArchiveRestoreIcon className="w-3.5 h-3.5 text-ink3" />取消归档</>
              : <><ArchiveIcon className="w-3.5 h-3.5 text-ink3" />归档</>}
          </button>
          <button role="menuitem" className={`${item} text-bad`} onClick={() => setView('confirm')}>
            <Trash2Icon className="w-3.5 h-3.5" />删除
          </button>
        </>
      ) : view === 'move' ? (
        <>
          <button role="menuitem" className={`${item} text-ink2`} onClick={() => setView('menu')}>
            <ChevronLeftIcon className="w-3.5 h-3.5" />移到项目
          </button>
          <div className="my-1 border-t border-line" />
          <div className="max-h-56 overflow-y-auto">
            {projects.length === 0 ? (
              <p className="px-2.5 py-2 text-xs text-ink3 leading-relaxed">
                还没有项目。先在对话列表的「项目」里新建一个。
              </p>
            ) : projects.map(p => (
              <button key={p.id} role="menuitem" className={`${item} text-ink`}
                      onClick={() => doMove(p.id)}>
                <FolderIcon className="w-3.5 h-3.5 text-ink3 flex-shrink-0" />
                <span className="flex-1 truncate">{p.name}</span>
                {p.id === conv.project_id && <CheckIcon className="w-3.5 h-3.5 text-accent flex-shrink-0" />}
              </button>
            ))}
          </div>
          {conv.project_id && (
            <>
              <div className="my-1 border-t border-line" />
              <button role="menuitem" className={`${item} text-ink`} onClick={() => doMove(null)}>
                <FolderOpenIcon className="w-3.5 h-3.5 text-ink3" />移出项目
              </button>
            </>
          )}
          {moveError && <p className="px-2.5 pt-1 text-xs text-bad" role="alert">{moveError}</p>}
          <p className="px-2.5 pt-1.5 pb-0.5 text-xs text-ink3 leading-relaxed">
            从下一轮开始使用新项目的指令和资料。
          </p>
        </>
      ) : (
        <div className="p-1.5">
          <p className="text-xs text-ink2 mb-1 leading-relaxed">
            确认删除「<span className="font-medium text-ink truncate inline-block max-w-[96px] align-bottom">{title}</span>」？
          </p>
          <p className="text-xs text-ink3 mb-2 leading-relaxed">
            {conv.running ? '正在进行的研究会被停止，' : ''}它的分享链接也会一并失效。{conv.archived ? '' : '只是不想看到它？可以归档。'}
          </p>
          <div className="flex gap-2 justify-end">
            <button role="menuitem" onClick={() => setView('menu')}
                    className="px-3 py-1 text-xs rounded-lg text-ink2 hover:bg-wash focus:bg-wash outline-none transition-colors">
              取消
            </button>
            <button role="menuitem" onClick={() => { onClose(); list.remove(conv.id); }}
                    className="px-3 py-1 text-xs rounded-lg bg-bad hover:brightness-95 focus:ring-2 focus:ring-bad/25 outline-none text-page transition-colors">
              确认删除
            </button>
          </div>
        </div>
      )}
    </div>,
    document.body,
  );
}
