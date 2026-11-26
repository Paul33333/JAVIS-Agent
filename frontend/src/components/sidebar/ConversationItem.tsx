import { useCallback, useEffect, useRef, useState } from 'react';
import { PinIcon, LoaderIcon, CalendarClockIcon, MoreHorizontalIcon, FolderIcon, ArchiveIcon, CheckIcon } from '../icons';
import type { Conversation } from '../../types';
import ConversationMenu from './ConversationMenu';
import { useSidebarList } from './listContext';
import { formatTime } from './utils';

/** Small 「项目名」 tag on a conversation listed outside its project. */
export function ProjectChip({ name }: { name: string }) {
  return (
    <span className="flex-shrink min-w-0 max-w-[96px] flex items-center gap-0.5 px-1 rounded text-xs text-ink3 bg-wash" title={`项目：${name}`}>
      <FolderIcon className="w-2.5 h-2.5 flex-shrink-0" /><span className="truncate">{name}</span>
    </span>
  );
}

/** 「已归档」 tag on an archived conversation listed outside the archive view. */
export function ArchivedChip() {
  return (
    <span className="flex-shrink-0 flex items-center gap-0.5 px-1 rounded text-xs text-ink3 bg-wash" title="已归档">
      <ArchiveIcon className="w-2.5 h-2.5" />已归档
    </span>
  );
}

/** One conversation row. A focusable element ([data-conv-row]) the list's
    keyboard navigation walks in DOM order; draggable onto a project or the
    drop dock; a checkbox replaces the status icon in selection mode.
    One line, like the mainstream chat sidebars: the date group carries the
    time (the exact one is in the title's tooltip). */
export default function ConversationItem({ conv, projectName, showArchived }: {
  conv: Conversation;
  /** Shown as a tag when the row is listed outside its project (search). */
  projectName?: string;
  /** Tag archived rows (search lists them alongside live ones). */
  showArchived?: boolean;
}) {
  const list = useSidebarList();
  const active = conv.id === list.activeId;
  const isEditing = list.editingId === conv.id;
  const selecting = list.selected.size > 0;
  const checked = list.selected.has(conv.id);
  const dragged = !!list.dragIds?.includes(conv.id);
  const inputRef = useRef<HTMLInputElement>(null);
  const [menuOpen, setMenuOpen] = useState(false);
  const menuBtnRef = useRef<HTMLButtonElement>(null);
  const closeMenu = useCallback(() => setMenuOpen(false), []);
  // A dot only where the user is not already looking.
  const unread = !active && !conv.running ? conv.unread : null;
  const title = conv.title || '新对话';

  useEffect(() => {
    if (isEditing && inputRef.current) {
      inputRef.current.focus();
      inputRef.current.select();
    }
  }, [isEditing]);

  return (
    <>
      <div
        data-conv-row={conv.id}
        // Roving focus: Tab reaches the open conversation; arrows walk the rest.
        tabIndex={active ? 0 : -1}
        aria-current={active ? 'page' : undefined}
        aria-label={selecting ? `${checked ? '已选择' : '未选择'}：${title}` : title}
        draggable={!isEditing && !list.inArchive}
        onDragStart={e => list.beginDrag(e, conv.id)}
        onDragEnd={list.endDrag}
        // Shift-click selects a range — not the text in between.
        onMouseDown={e => { if (e.shiftKey) e.preventDefault(); }}
        onClick={e => list.rowClick(e, conv.id)}
        onKeyDown={e => list.rowKeyDown(e, conv)}
        onDoubleClick={(e) => {
          e.stopPropagation();
          if (!selecting) list.startEdit(conv);
        }}
        className={`w-full text-left pl-2.5 pr-2 py-[5px] rounded-lg text-sm group transition-colors cursor-pointer outline-none focus-visible:ring-2 focus-visible:ring-accent/25 border
          ${checked
            ? 'bg-wash2 border-line2'
            : active
              ? 'bg-wash2 border-transparent'
              : 'hover:bg-wash border-transparent'
          }
          ${dragged ? 'opacity-50' : ''}
        `}
      >
        <div className="flex items-center justify-between gap-1">
          {isEditing ? (
            <input
              ref={inputRef}
              value={list.editTitle}
              onChange={e => list.setEditTitle(e.target.value)}
              onKeyDown={e => {
                e.stopPropagation();
                if (e.key === 'Enter') list.commitEdit();
                if (e.key === 'Escape') list.cancelEdit();
              }}
              onBlur={() => list.commitEdit()}
              onClick={e => e.stopPropagation()}
              className="text-xs bg-panel border border-line2 rounded px-1.5 py-0.5 outline-none focus:border-ink3 flex-1 min-w-0 text-ink"
              maxLength={120}
            />
          ) : (
            <span className="flex items-center gap-1.5 min-w-0">
            {selecting ? (
              <span role="checkbox" aria-checked={checked} aria-hidden="true"
                    className={`flex-shrink-0 w-3.5 h-3.5 rounded flex items-center justify-center border transition-colors ${
                      checked ? 'bg-solid border-accent/30 text-onsolid' : 'border-line2 bg-raised'}`}>
                {checked && <CheckIcon className="w-2.5 h-2.5" />}
              </span>
            ) : conv.running && !active ? (
              <span className="flex-shrink-0" title="研究进行中" aria-label="研究进行中" role="status">
                <LoaderIcon className="w-3 h-3 text-accent animate-spin-slow" />
              </span>
            ) : conv.scheduled_task_id && (
              <span className="flex-shrink-0" title="由定时任务生成">
                <CalendarClockIcon className="w-3 h-3 text-ink2" />
              </span>
            )}
            <span
              className={`truncate text-[13px] ${active || unread ? 'text-ink font-semibold' : 'text-ink2'}`}
              title={`${title} — ${formatTime(conv.updated_at)}${conv.pinned ? ' (已置顶)' : ''}`}
            >
              {title}
            </span>
            {projectName && <ProjectChip name={projectName} />}
            {showArchived && conv.archived && <ArchivedChip />}
            </span>
          )}

          <div className="flex items-center gap-1 flex-shrink-0">
            {unread && (
              <span
                className={`w-2 h-2 rounded-full ${unread === 'failed' ? 'bg-bad' : 'bg-accent'}`}
                title={unread === 'failed' ? '运行失败，尚未查看' : '有新结果，尚未查看'}
                aria-label={unread === 'failed' ? '运行失败，尚未查看' : '有新结果，尚未查看'}
                role="status"
              />
            )}
            {conv.pinned && !conv.archived && (
              <span title="已置顶" aria-label="已置顶" className="flex"><PinIcon filled className="w-3.5 h-3.5 text-ink2" /></span>
            )}
            {/* md:opacity-0 (not plain opacity-0): touch devices have no hover,
                so a hover-only button would be invisible there yet clickable.
                Hidden in selection mode: a click there selects the row. */}
            {!selecting && (
              <button
                ref={menuBtnRef}
                onClick={(e) => { e.stopPropagation(); setMenuOpen(v => !v); }}
                onDoubleClick={e => e.stopPropagation()}
                onKeyDown={e => e.stopPropagation()}
                className={`relative hit w-6 h-6 -mr-1 flex items-center justify-center rounded-md text-ink3 hover:text-ink hover:bg-wash2 focus:opacity-100 outline-none focus-visible:ring-2 focus-visible:ring-accent/25 transition-all
                  ${active || menuOpen ? 'opacity-100' : 'md:opacity-0 md:group-hover:opacity-100'}`}
                title="更多操作"
                aria-label="更多操作"
                aria-haspopup="menu"
                aria-expanded={menuOpen}
              >
                <MoreHorizontalIcon className="w-4 h-4" />
              </button>
            )}
          </div>
        </div>
      </div>

      {menuOpen && <ConversationMenu conv={conv} anchorRef={menuBtnRef} onClose={closeMenu} />}
    </>
  );
}
