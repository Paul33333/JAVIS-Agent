import { createContext, useContext } from 'react';
import type { Conversation } from '../../types';

/** Where a dragged set of conversations can land. */
export type DropTarget =
  | { kind: 'project'; projectId: string }
  | { kind: 'unfile' }
  | { kind: 'archive' };

/**
 * Everything a conversation row needs from the sidebar, shared by the plain
 * list and the archive view (rows are rendered at more than one depth;
 * threading a dozen callbacks through each was the old shape).
 * Provided by SidebarContent.
 */
export interface SidebarListApi {
  activeId: string | null;
  /** The archive view is open — rows offer 取消归档 and are not draggable. */
  inArchive: boolean;

  editingId: string | null;
  editTitle: string;
  startEdit: (conv: Conversation) => void;
  setEditTitle: (v: string) => void;
  commitEdit: () => void;
  cancelEdit: () => void;

  open: (id: string) => void;
  remove: (id: string) => void;
  togglePin: (conv: Conversation) => void;
  setArchived: (ids: string[], archived: boolean) => void;

  /** Non-empty ⇔ selection mode. */
  selected: Set<string>;
  /** Row click: opens, or (⌘/Ctrl, Shift, selection mode) selects. */
  rowClick: (e: React.MouseEvent, id: string) => void;
  toggleSelect: (id: string) => void;
  rowKeyDown: (e: React.KeyboardEvent<HTMLElement>, conv: Conversation) => void;

  /** Ids being dragged, null when no drag is in progress. */
  dragIds: string[] | null;
  beginDrag: (e: React.DragEvent, id: string) => void;
  endDrag: () => void;
  drop: (target: DropTarget) => void;
}

export const SidebarListContext = createContext<SidebarListApi | null>(null);

export function useSidebarList(): SidebarListApi {
  const api = useContext(SidebarListContext);
  if (!api) throw new Error('useSidebarList outside SidebarListContext');
  return api;
}
