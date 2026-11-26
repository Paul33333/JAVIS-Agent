import { ArchiveIcon, FolderOpenIcon } from '../icons';
import { useSidebarList, type DropTarget } from './listContext';
import { isConversationDrag, useDropHighlight } from './utils';

/** Drop zones pinned to the bottom of the list while a conversation drag is
    in progress: 归档, and 移出项目 when something dragged is in a project.
    Projects themselves are drop targets in the 项目 section. */
export default function DropDock({ anyFiled }: { anyFiled: boolean }) {
  const { dragIds } = useSidebarList();
  if (!dragIds) return null;
  const n = dragIds.length;
  return (
    <div className="sticky bottom-0 z-10 px-2 pt-2 pb-2 bg-gradient-to-t from-page via-page to-transparent">
      <div className="flex gap-1.5">
        <Zone target={{ kind: 'archive' }} label={n > 1 ? `归档 ${n} 个对话` : '归档'}
              icon={<ArchiveIcon className="w-3.5 h-3.5" />} />
        {anyFiled && (
          <Zone target={{ kind: 'unfile' }} label="移出项目" icon={<FolderOpenIcon className="w-3.5 h-3.5" />} />
        )}
      </div>
    </div>
  );
}

function Zone({ target, label, icon }: { target: DropTarget; label: string; icon: React.ReactNode }) {
  const { drop, dragIds } = useSidebarList();
  const { over, handlers, reset } = useDropHighlight(true, !!dragIds);
  return (
    <div
      data-drop-zone={target.kind}
      {...handlers}
      onDrop={e => {
        if (!isConversationDrag(e)) return;
        e.preventDefault();
        reset();
        drop(target);
      }}
      className={`flex-1 flex items-center justify-center gap-1.5 h-10 rounded-xl border-2 border-dashed text-xs font-medium transition-colors ${
        over
          ? 'border-accent/30 bg-accent-wash text-accent'
          : 'border-line2 bg-raised/80 text-ink2'
      }`}
    >
      {icon}{label}
    </div>
  );
}
