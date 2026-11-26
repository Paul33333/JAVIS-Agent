import { useEffect, useRef, useState } from 'react';
import type { Conversation } from '../../types';

export function formatTime(iso: string): string {
  const d = new Date(iso);
  const now = new Date();
  const diffMs = now.getTime() - d.getTime();
  const diffMin = Math.floor(diffMs / 60000);
  const diffHr = Math.floor(diffMs / 3600000);

  if (diffMin < 1) return '刚刚';
  if (diffMin < 60) return `${diffMin} 分钟前`;
  if (diffHr < 24) return `${diffHr} 小时前`;
  if (diffHr < 48) return '昨天';

  const dayNames = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'];
  if (diffHr < 168) return dayNames[d.getDay()];

  return `${d.getMonth() + 1}/${d.getDate()}`;
}

export type GroupKey = 'pinned' | 'today' | 'yesterday' | 'thisWeek' | 'older';

export const GROUP_LABELS: Record<GroupKey, string> = {
  pinned: '',
  today: '今天',
  yesterday: '昨天',
  thisWeek: '本周',
  older: '更早',
};

function getGroupKey(iso: string): GroupKey {
  const d = new Date(iso);
  const now = new Date();
  const todayStart = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const yesterdayStart = todayStart - 86400000;
  const weekStart = todayStart - 7 * 86400000;
  const t = d.getTime();

  if (t >= todayStart) return 'today';
  if (t >= yesterdayStart) return 'yesterday';
  if (t >= weekStart) return 'thisWeek';
  return 'older';
}

export function groupConversations(convs: Conversation[]): { key: GroupKey; convs: Conversation[] }[] {
  const groups: Record<string, Conversation[]> = {};
  for (const c of convs) {
    const key = getGroupKey(c.updated_at);
    if (!groups[key]) groups[key] = [];
    groups[key].push(c);
  }
  const order: GroupKey[] = ['today', 'yesterday', 'thisWeek', 'older'];
  return order
    .filter(k => groups[k]?.length)
    .map(k => ({ key: k, convs: groups[k] }));
}

export const IS_MAC = typeof navigator !== 'undefined' && /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent);

/** ⌘-click on macOS, Ctrl-click elsewhere (Ctrl-click is the context menu on a Mac). */
export function isToggleClick(e: { metaKey: boolean; ctrlKey: boolean }): boolean {
  return IS_MAC ? e.metaKey : e.ctrlKey;
}

/** dataTransfer type of a sidebar conversation drag. Drop targets accept
    only drags carrying it — a file or a text selection dragged over the
    sidebar must not light them up. */
export const CONV_DRAG_TYPE = 'application/x-dra-conversations';

export function isConversationDrag(e: React.DragEvent): boolean {
  return Array.from(e.dataTransfer.types).includes(CONV_DRAG_TYPE);
}

/**
 * "A conversation drag is over me" for a drop target. Counts enter/leave
 * depth instead of checking `relatedTarget`: Chrome reports it as null when
 * the pointer crosses between the target's own children, which turned the
 * highlight off until the next dragover (a flicker; a stuck "off" under a
 * synthetic drag). Resets when the drag ends anywhere (`dragging` false).
 */
export function useDropHighlight(accepts: boolean, dragging: boolean) {
  const depth = useRef(0);
  const [over, setOver] = useState(false);
  useEffect(() => { if (!dragging) { depth.current = 0; setOver(false); } }, [dragging]);
  return {
    over,
    handlers: {
      onDragEnter: (e: React.DragEvent) => {
        if (!accepts || !isConversationDrag(e)) return;
        depth.current += 1;
        setOver(true);
      },
      onDragLeave: (e: React.DragEvent) => {
        if (!accepts || !isConversationDrag(e)) return;
        depth.current = Math.max(0, depth.current - 1);
        if (depth.current === 0) setOver(false);
      },
      onDragOver: (e: React.DragEvent) => {
        if (!accepts || !isConversationDrag(e)) return;
        e.preventDefault();
        e.dataTransfer.dropEffect = 'move';
      },
    },
    /** Call from onDrop before acting. */
    reset: () => { depth.current = 0; setOver(false); },
  };
}
