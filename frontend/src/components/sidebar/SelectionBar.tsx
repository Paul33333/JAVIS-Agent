import { useEffect, useRef, useState } from 'react';
import { useProjectStore } from '../../store/projectStore';
import {
  XIcon, ArchiveIcon, ArchiveRestoreIcon, FolderInputIcon, FolderIcon, FolderOpenIcon, Trash2Icon, LoaderIcon,
} from '../icons';

/** The multi-select action bar, between the search box and the list.
    Delete confirms in place (it is the only irreversible action — archive
    and move come with an undo notice instead). */
export default function SelectionBar({
  count, visibleCount, inArchive, anyFiled, runningCount, confirming, busy,
  onConfirming, onSelectAll, onClear, onArchive, onMove, onDelete,
}: {
  count: number;
  /** Rows on screen — 全选 turns into 全不选 once they are all selected. */
  visibleCount: number;
  inArchive: boolean;
  /** Some selected conversation is in a project (offers 移出项目). */
  anyFiled: boolean;
  runningCount: number;
  confirming: boolean;
  busy: boolean;
  onConfirming: (v: boolean) => void;
  onSelectAll: () => void;
  onClear: () => void;
  onArchive: (archived: boolean) => void;
  onMove: (projectId: string | null) => void;
  onDelete: () => void;
}) {
  const projects = useProjectStore(s => s.projects);
  const [moving, setMoving] = useState(false);
  const moveRef = useRef<HTMLDivElement>(null);
  const allSelected = count >= visibleCount;

  useEffect(() => {
    if (!moving) return;
    const onDown = (e: MouseEvent) => { if (!moveRef.current?.contains(e.target as Node)) setMoving(false); };
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') { e.stopPropagation(); setMoving(false); } };
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey, true);
    return () => { document.removeEventListener('mousedown', onDown); document.removeEventListener('keydown', onKey, true); };
  }, [moving]);

  const btn = 'h-7 px-2 flex items-center gap-1 rounded-lg text-xs font-medium transition-colors disabled:opacity-40 disabled:cursor-not-allowed outline-none focus-visible:ring-2 focus-visible:ring-accent/25';
  const plain = `${btn} text-ink2 hover:bg-wash2`;

  return (
    <div className="mx-3 mb-2 rounded-xl bg-wash2"
         role="toolbar" aria-label="批量操作">
      <div className="flex items-center gap-1 px-2 pt-1.5">
        <span className="text-xs font-semibold text-ink num" aria-live="polite">
          已选 {count} 项
        </span>
        <button onClick={allSelected ? onClear : onSelectAll}
                className="ml-1 text-xs text-ink2 hover:text-ink">
          {allSelected ? '全不选' : '全选'}
        </button>
        <button onClick={onClear} title="退出多选（Esc）" aria-label="退出多选"
                className="ml-auto w-6 h-6 flex items-center justify-center rounded-md text-ink3 hover:text-ink hover:bg-wash2">
          <XIcon className="w-3.5 h-3.5" />
        </button>
      </div>

      {confirming ? (
        <div className="px-2.5 pt-1 pb-2">
          <p className="text-xs leading-relaxed text-ink2">
            删除这 {count} 个对话？{runningCount > 0 ? `其中 ${runningCount} 个正在研究，会被停止。` : ''}它们的分享链接也会一并失效，无法恢复。
          </p>
          <div className="mt-1.5 flex justify-end gap-1.5">
            <button onClick={() => onConfirming(false)} disabled={busy} className={plain}>取消</button>
            <button onClick={onDelete} disabled={busy} autoFocus
                    className={`${btn} bg-bad hover:brightness-95 text-page focus-visible:ring-bad/25`}>
              {busy && <LoaderIcon className="w-3 h-3 animate-spin-slow" />}确认删除
            </button>
          </div>
        </div>
      ) : (
        <div className="relative flex items-center gap-0.5 px-1 pt-0.5 pb-1.5">
          {inArchive ? (
            <button onClick={() => onArchive(false)} disabled={busy} className={plain}>
              <ArchiveRestoreIcon className="w-3.5 h-3.5" />恢复
            </button>
          ) : (
            <button onClick={() => onArchive(true)} disabled={busy} className={plain}>
              <ArchiveIcon className="w-3.5 h-3.5" />归档
            </button>
          )}
          <div ref={moveRef} className="relative">
            <button onClick={() => setMoving(v => !v)} disabled={busy} className={plain}
                    aria-haspopup="menu" aria-expanded={moving}>
              <FolderInputIcon className="w-3.5 h-3.5" />移到项目
            </button>
            {moving && (
              <div role="menu" className="absolute left-0 top-full mt-1 z-30 w-48 p-1.5 rounded-xl border border-line bg-raised shadow-xl animate-fade-in-up">
                <div className="max-h-56 overflow-y-auto">
                  {projects.length === 0 ? (
                    <p className="px-2.5 py-2 text-xs text-ink3 leading-relaxed">
                      还没有项目。先在对话列表的「项目」里新建一个。
                    </p>
                  ) : projects.map(p => (
                    <button key={p.id} role="menuitem" onClick={() => { setMoving(false); onMove(p.id); }}
                            className="w-full flex items-center gap-2 px-2.5 py-1.5 rounded-lg text-left text-[13px] text-ink hover:bg-wash outline-none focus:bg-wash">
                      <FolderIcon className="w-3.5 h-3.5 flex-shrink-0 text-ink3" /><span className="truncate">{p.name}</span>
                    </button>
                  ))}
                </div>
                {anyFiled && (
                  <>
                    <div className="my-1 border-t border-line" />
                    <button role="menuitem" onClick={() => { setMoving(false); onMove(null); }}
                            className="w-full flex items-center gap-2 px-2.5 py-1.5 rounded-lg text-left text-[13px] text-ink hover:bg-wash outline-none focus:bg-wash">
                      <FolderOpenIcon className="w-3.5 h-3.5 flex-shrink-0 text-ink3" />移出项目
                    </button>
                  </>
                )}
              </div>
            )}
          </div>
          <button onClick={() => onConfirming(true)} disabled={busy}
                  className={`${btn} ml-auto text-bad hover:bg-bad-wash`}>
            <Trash2Icon className="w-3.5 h-3.5" />删除
          </button>
        </div>
      )}
    </div>
  );
}
