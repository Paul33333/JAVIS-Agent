import { useEffect, useState, useCallback, useMemo, useRef } from 'react';
import { useMatch, useNavigate } from 'react-router-dom';
import { useChatStore, openNewChat } from '../../store/chatStore';
import { useResponsiveContext } from '../../contexts/ResponsiveContext';
import { useProjectStore } from '../../store/projectStore';
import { useLiveStore } from '../../store/liveEvents';
import { useConversationSearch, SEARCH_MIN_CHARS } from '../../hooks/useConversationSearch';
import {
  SearchIcon, XIcon, PlusIcon, LoaderIcon, ArchiveIcon, ChevronLeftIcon, ChevronRightIcon, SidebarIcon,
} from '../icons';
import type { Conversation, ConversationBatchAction } from '../../types';
import ConversationItem from './ConversationItem';
import SearchResults from './SearchResults';
import ProjectsSection from './ProjectsSection';
import { useJavisStore } from '../../store/javisStore';
import SelectionBar from './SelectionBar';
import DropDock from './DropDock';
import { SidebarListContext, type SidebarListApi, type DropTarget } from './listContext';
import { useSidebarWidth, SidebarResizeHandle } from './useSidebarWidth';
import Rail, { RAIL_WIDTH } from '../shell/Rail';
import { useSection } from '../shell/sections';
import { GROUP_LABELS, CONV_DRAG_TYPE, groupConversations, isToggleClick } from './utils';

const COLLAPSED_KEY = 'dra-sidebar-collapsed';
const NOTICE_MS = 6000;

/** Keyboard-walkable items of the list, in DOM (= visual) order. */
const NAV_SELECTOR = '[data-conv-row], [data-search-hit]';

interface Notice {
  text: string;
  tone: 'info' | 'error';
  undo?: () => void;
}

/** The open conversation is gone (deleted / archived): land on the new-chat
    draft, as the home page does. */
function landAfterRemoval(navigate: ReturnType<typeof useNavigate>) {
  useChatStore.getState().enterDraft(null);
  navigate('/', { replace: true });
}

function ConversationGroup({ label, convs, projectNames, showArchived }: {
  label: string; convs: Conversation[];
  projectNames?: Record<string, string>; showArchived?: boolean;
}) {
  if (convs.length === 0) return null;
  return (
    <div>
      {label && (
        <div className="text-xs text-ink3 pl-[18px] pt-4 pb-1 select-none">
          {label}
        </div>
      )}
      <div className="space-y-0.5 px-2">
        {convs.map(conv => (
          <ConversationItem
            key={conv.id} conv={conv} showArchived={showArchived}
            projectName={conv.project_id ? projectNames?.[conv.project_id] : undefined}
          />
        ))}
      </div>
    </div>
  );
}

// ── SidebarContent ────────────────────────────────────────────────────────

interface SidebarContentProps {
  onClose?: () => void;
  onCollapse?: () => void;
}

function SidebarContent({ onClose, onCollapse }: SidebarContentProps) {
  const navigate = useNavigate();
  const mainlineId = useJavisStore(s => s.mainlineId);
  const conversations = useChatStore(s => s.conversations);
  const currentConversationId = useChatStore(s => s.currentConversationId);
  const conversationsLoading = useChatStore(s => s.conversationsLoading);
  const deleteConversation = useChatStore(s => s.deleteConversation);
  const renameConversation = useChatStore(s => s.renameConversation);
  const togglePin = useChatStore(s => s.togglePin);
  const batchConversations = useChatStore(s => s.batchConversations);

  const { setMobileSidebarOpen } = useResponsiveContext();
  // On the task pages no conversation is "open", whatever the store holds.
  const onChat = !!useMatch('/chat/:id');
  const activeId = onChat ? currentConversationId : null;
  const [searchQuery, setSearchQuery] = useState('');
  const searchInputRef = useRef<HTMLInputElement>(null);
  const listRef = useRef<HTMLDivElement>(null);
  const trimmedQuery = searchQuery.trim();
  const search = useConversationSearch(searchQuery);
  // Server results replace the local title filter once they are for the
  // query on screen; while a newer one is in flight the title filter shows.
  const showServerResults = trimmedQuery.length >= SEARCH_MIN_CHARS && search.query === trimmedQuery && !search.error;
  const searching = !!trimmedQuery;

  const [view, setView] = useState<'list' | 'archive'>('list');
  const inArchive = view === 'archive' && !searching;
  const [editingId, setEditingId] = useState<string | null>(null);
  const [editTitle, setEditTitle] = useState('');
  const [selected, setSelected] = useState<Set<string>>(() => new Set());
  const anchorRef = useRef<string | null>(null);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [busy, setBusy] = useState(false);
  const [dragIds, setDragIds] = useState<string[] | null>(null);
  const [notice, setNotice] = useState<Notice | null>(null);

  useEffect(() => {
    if (!notice) return;
    const t = setTimeout(() => setNotice(null), NOTICE_MS);
    return () => clearTimeout(t);
  }, [notice]);

  const projects = useProjectStore(s => s.projects);
  const projectNames = useMemo(
    () => Object.fromEntries(projects.map(p => [p.id, p.name])) as Record<string, string>,
    [projects]);
  // Which project row a conversation rolls up into (its spinner / unread dot).
  // A project not in the list (another tab just created it, or the list
  // failed to load) has no row; the conversation is in the time list anyway.
  const isFiled = useCallback(
    (c: Conversation) => !!c.project_id && c.project_id in projectNames,
    [projectNames]);

  const live = useMemo(() => conversations.filter(c => !c.archived), [conversations]);
  const archived = useMemo(
    () => conversations.filter(c => c.archived)
      .sort((a, b) => (b.archived_at || '').localeCompare(a.archived_at || '')),
    [conversations]);
  const convsByProject = useMemo(() => {
    const by: Record<string, Conversation[]> = {};
    for (const c of live) {
      if (isFiled(c)) (by[c.project_id!] ||= []).push(c);
    }
    return by;
  }, [live, isFiled]);

  const { pinnedConvs, groupedConvs } = useMemo(() => {
    // Every live conversation is in the time groups, a project's ones too
    // (tagged with the project): 今天 is what the user did today. They used to
    // live under their project row instead, which kept every project the user
    // had visited expanded above 今天 (measured live, 2026-11-12: 今天 pushed
    // ~400px below a laptop's list). A search covers all, archived included.
    // The Javis main line has its own entry (JavisNavButton) — not listed
    // twice. A search still finds it.
    // A Javis task's conversation is reached from the main line's 任务 strip
    // (javis.md §P3.9): not listed either; a search finds it too.
    let filtered = live.filter(c => c.id !== mainlineId && !c.javis_task_id);
    if (searching) {
      const q = trimmedQuery.toLowerCase();
      filtered = conversations.filter(c => c.title.toLowerCase().includes(q));
    }
    const pinned = filtered.filter(c => c.pinned && !c.archived);
    const unpinned = filtered.filter(c => !(c.pinned && !c.archived));
    return { pinnedConvs: pinned, groupedConvs: groupConversations(unpinned) };
  }, [conversations, live, searching, trimmedQuery, mainlineId]);

  const closeSidebar = useCallback(() => {
    if (onClose) onClose();
    else setMobileSidebarOpen(false);
  }, [onClose, setMobileSidebarOpen]);

  // ── Selection ───────────────────────────────────────────────────────────

  const navItems = useCallback(
    () => Array.from(listRef.current?.querySelectorAll<HTMLElement>(NAV_SELECTOR) || []), []);
  const rowIds = useCallback(
    () => navItems().map(el => el.dataset.convRow).filter((x): x is string => !!x), [navItems]);
  /** The selection in on-screen order (batch results and undo read in order). */
  const orderedSelection = useCallback(() => {
    const order = rowIds();
    return [...selected].sort((a, b) => order.indexOf(a) - order.indexOf(b));
  }, [rowIds, selected]);

  const clearSelection = useCallback(() => {
    setSelected(new Set());
    setConfirmDelete(false);
    anchorRef.current = null;
  }, []);

  // A selection is about the rows on screen: a new query or view starts over,
  // and rows that left the view (deleted, archived elsewhere) drop out.
  useEffect(() => { clearSelection(); }, [trimmedQuery, inArchive, clearSelection]);
  useEffect(() => {
    setSelected(prev => {
      if (prev.size === 0) return prev;
      const stillShown = (id: string) => {
        const c = conversations.find(x => x.id === id);
        return !!c && (searching || !!c.archived === inArchive);
      };
      const next = new Set([...prev].filter(stillShown));
      return next.size === prev.size ? prev : next;
    });
  }, [conversations, inArchive, searching]);
  useEffect(() => { if (selected.size === 0) setConfirmDelete(false); }, [selected]);

  const toggleSelect = useCallback((id: string) => {
    anchorRef.current = id;
    setSelected(prev => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id); else next.add(id);
      return next;
    });
  }, []);

  const selectRange = useCallback((from: string, to: string) => {
    const order = rowIds();
    const i = order.indexOf(from), j = order.indexOf(to);
    if (i < 0 || j < 0) { toggleSelect(to); return; }
    const [a, b] = i < j ? [i, j] : [j, i];
    setSelected(prev => new Set([...prev, ...order.slice(a, b + 1)]));
  }, [rowIds, toggleSelect]);

  // Escape leaves selection mode from anywhere (menus handle their own Escape first).
  useEffect(() => {
    if (selected.size === 0) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape' || e.defaultPrevented) return;
      if (document.querySelector('[role="menu"]')) return;
      clearSelection();
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [selected.size, clearSelection]);

  // ── Navigation ──────────────────────────────────────────────────────────

  // Allowed mid-run: runs are detached server-side, so leaving a running
  // conversation doesn't stop it (the sidebar spinner marks it instead).
  const handleNewChat = useCallback(() => {
    openNewChat(navigate);
    closeSidebar();
  }, [navigate, closeSidebar]);

  // Navigate only — ChatPage loads the conversation off the :id param. Calling
  // window.history.pushState here (as this used to) moves the URL without
  // telling the router, which desyncs it and breaks the browser back button.
  const handleSelect = useCallback((id: string) => {
    navigate(`/chat/${id}`);
    closeSidebar();
  }, [navigate, closeSidebar]);

  // A content hit opens its conversation and scrolls to the turn (ChatPage
  // reads `jumpTurn` from the navigation state).
  const handleOpenHit = useCallback((id: string, turn?: number) => {
    navigate(`/chat/${id}`, { state: turn != null ? { jumpTurn: turn } : null });
    closeSidebar();
  }, [navigate, closeSidebar]);

  const handleDelete = useCallback(async (id: string) => {
    const wasCurrent = id === useChatStore.getState().currentConversationId;
    await deleteConversation(id);
    // The active conversation is gone — the URL now points at a dead id, so
    // land somewhere real instead of leaving a blank page behind.
    if (wasCurrent) landAfterRemoval(navigate);
  }, [deleteConversation, navigate]);

  // ── Batch actions (selection bar, menu, drag & drop) ────────────────────

  const runBatch = useCallback(async (action: ConversationBatchAction, ids: string[], projectId?: string | null) => {
    setBusy(true);
    try {
      const res = await batchConversations(action, ids, projectId);
      if (action === 'move' || action === 'delete') useProjectStore.getState().fetchProjects();
      return res;
    } catch (err) {
      setNotice({ text: err instanceof Error ? err.message : '操作失败，请重试', tone: 'error' });
      return null;
    } finally {
      setBusy(false);
    }
  }, [batchConversations]);

  const failedSuffix = (n: number) => (n ? `，${n} 个未能完成` : '');

  const setArchived = useCallback(async (ids: string[], toArchive: boolean) => {
    if (ids.length === 0) return;
    const res = await runBatch(toArchive ? 'archive' : 'unarchive', ids);
    if (!res) return;
    clearSelection();
    const n = res.done.length;
    if (n === 0) { setNotice({ text: '操作失败，请重试', tone: 'error' }); return; }
    setNotice({
      text: `${toArchive ? '已归档' : '已恢复'} ${n} 个对话${failedSuffix(res.failed.length)}`,
      tone: res.failed.length ? 'error' : 'info',
      undo: () => { setNotice(null); runBatch(toArchive ? 'unarchive' : 'archive', res.done); },
    });
  }, [runBatch, clearSelection]);

  const moveTo = useCallback(async (ids: string[], projectId: string | null) => {
    const prev = new Map(useChatStore.getState().conversations
      .filter(c => ids.includes(c.id)).map(c => [c.id, c.project_id ?? null]));
    const todo = ids.filter(id => prev.has(id) && prev.get(id) !== projectId);
    if (todo.length === 0) return;
    const res = await runBatch('move', todo, projectId);
    if (!res) return;
    clearSelection();
    const n = res.done.length;
    if (n === 0) { setNotice({ text: '移动失败，请重试', tone: 'error' }); return; }
    const where = projectId ? `移到「${projectNames[projectId] ?? '项目'}」` : '移出项目';
    setNotice({
      text: `已将 ${n} 个对话${where}${failedSuffix(res.failed.length)}`,
      tone: res.failed.length ? 'error' : 'info',
      undo: async () => {
        setNotice(null);
        // Back where each one came from — a selection can span projects.
        const groups = new Map<string | null, string[]>();
        for (const id of res.done) {
          const p = prev.get(id) ?? null;
          groups.set(p, [...(groups.get(p) || []), id]);
        }
        for (const [p, group] of groups) await runBatch('move', group, p);
      },
    });
  }, [runBatch, clearSelection, projectNames]);

  const deleteSelected = useCallback(async () => {
    const ids = orderedSelection();
    const current = useChatStore.getState().currentConversationId;
    const res = await runBatch('delete', ids);
    if (!res) return;
    clearSelection();
    setNotice({
      text: `已删除 ${res.done.length} 个对话${failedSuffix(res.failed.length)}`,
      tone: res.failed.length ? 'error' : 'info',
    });
    if (current && res.done.includes(current)) landAfterRemoval(navigate);
  }, [orderedSelection, runBatch, clearSelection, navigate]);

  // ── Drag & drop ─────────────────────────────────────────────────────────

  const beginDrag = useCallback((e: React.DragEvent, id: string) => {
    const ids = selected.has(id) ? orderedSelection() : [id];
    e.dataTransfer.setData(CONV_DRAG_TYPE, JSON.stringify(ids));
    e.dataTransfer.effectAllowed = 'move';
    if (ids.length > 1) {
      // A stack label rather than a screenshot of one row: the drag carries
      // the whole selection.
      const ghost = document.createElement('div');
      ghost.textContent = `${ids.length} 个对话`;
      ghost.className = 'fixed -top-20 left-0 px-3 py-1.5 rounded-lg bg-solid text-onsolid text-xs font-semibold shadow-lg';
      document.body.appendChild(ghost);
      e.dataTransfer.setDragImage(ghost, 12, 12);
      setTimeout(() => ghost.remove(), 0);
    }
    // Deferred: changing the DOM inside dragstart (the drop dock appears)
    // makes Chrome abort the drag.
    setTimeout(() => setDragIds(ids), 0);
  }, [selected, orderedSelection]);

  const endDrag = useCallback(() => setDragIds(null), []);

  const drop = useCallback((target: DropTarget) => {
    const ids = dragIds;
    setDragIds(null);
    if (!ids?.length) return;
    if (target.kind === 'archive') setArchived(ids, true);
    else if (target.kind === 'project') moveTo(ids, target.projectId);
    else moveTo(ids.filter(id => conversations.find(c => c.id === id)?.project_id), null);
  }, [dragIds, setArchived, moveTo, conversations]);

  // ── Rows ────────────────────────────────────────────────────────────────

  const startEdit = useCallback((conv: Conversation) => {
    setEditingId(conv.id);
    setEditTitle(conv.title);
  }, []);

  const commitEdit = useCallback(() => {
    if (editingId && editTitle.trim()) {
      renameConversation(editingId, editTitle.trim());
    }
    setEditingId(null);
    setEditTitle('');
  }, [editingId, editTitle, renameConversation]);

  const cancelEdit = useCallback(() => {
    setEditingId(null);
    setEditTitle('');
  }, []);

  const rowClick = useCallback((e: React.MouseEvent, id: string) => {
    if (e.shiftKey && anchorRef.current && anchorRef.current !== id) {
      selectRange(anchorRef.current, id);
      anchorRef.current = id;
    } else if (isToggleClick(e) || e.shiftKey || selected.size > 0) {
      toggleSelect(id);
    } else {
      handleSelect(id);
    }
  }, [selected.size, selectRange, toggleSelect, handleSelect]);

  /** Arrow keys walk rows (and search hits); ↑ on the first returns to search. */
  const moveFocus = useCallback((from: HTMLElement, key: string): HTMLElement | null => {
    const items = navItems();
    const i = items.indexOf(from);
    const j = key === 'ArrowDown' ? i + 1 : key === 'ArrowUp' ? i - 1 : key === 'Home' ? 0 : items.length - 1;
    if (j < 0) { searchInputRef.current?.focus(); return null; }
    const next = items[Math.min(j, items.length - 1)];
    next?.focus();
    return next ?? null;
  }, [navItems]);

  const rowKeyDown = useCallback((e: React.KeyboardEvent<HTMLElement>, conv: Conversation) => {
    if (e.target !== e.currentTarget) return; // the rename input, the ⋯ button
    switch (e.key) {
      case 'ArrowDown': case 'ArrowUp': case 'Home': case 'End': {
        e.preventDefault();
        const next = moveFocus(e.currentTarget, e.key);
        // Shift+↑/↓ grows the selection like Shift-click.
        const nextId = next?.dataset.convRow;
        if (e.shiftKey && nextId && (e.key === 'ArrowDown' || e.key === 'ArrowUp')) {
          setSelected(prev => new Set([...prev, conv.id, nextId]));
          anchorRef.current = nextId;
        }
        break;
      }
      case 'Enter':
        e.preventDefault();
        handleSelect(conv.id);
        break;
      case ' ':
        e.preventDefault();
        toggleSelect(conv.id);
        break;
      case 'F2':
        e.preventDefault();
        startEdit(conv);
        break;
      case 'Delete': case 'Backspace':
        e.preventDefault();
        if (!selected.has(conv.id)) setSelected(prev => new Set([...prev, conv.id]));
        setConfirmDelete(true);
        break;
      case 'Escape':
        if (selected.size > 0) { e.preventDefault(); clearSelection(); }
        break;
    }
  }, [moveFocus, handleSelect, toggleSelect, startEdit, selected, clearSelection]);

  const api: SidebarListApi = {
    activeId, inArchive,
    editingId, editTitle, startEdit, setEditTitle, commitEdit, cancelEdit,
    open: handleSelect, remove: handleDelete,
    togglePin: (conv) => togglePin(conv.id, !conv.pinned),
    setArchived,
    selected, rowClick, toggleSelect, rowKeyDown,
    dragIds, beginDrag, endDrag, drop,
  };

  const hasResults = pinnedConvs.length > 0 || groupedConvs.some(g => g.convs.length > 0);
  // The main line has its own entry, so it does not count as a listed one.
  const listedCount = conversations.filter(c => c.id !== mainlineId && !c.javis_task_id).length;
  const selectedConvs = conversations.filter(c => selected.has(c.id));
  const dragFiled = !!dragIds?.some(id => conversations.find(c => c.id === id)?.project_id);

  const onSearchKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'Escape') { setSearchQuery(''); e.currentTarget.blur(); }
    if (e.key === 'ArrowDown') {
      const first = listRef.current?.querySelector<HTMLElement>(NAV_SELECTOR);
      if (first) { e.preventDefault(); first.focus(); }
    }
  };

  return (
    <SidebarListContext.Provider value={api}>
      <div className="flex items-center gap-0.5 pl-4 pr-2 pt-3 pb-2">
        <h2 className="flex-1 text-[15px] font-semibold text-ink" title="不进主线的对话：它不会跟进或提醒；记忆照常共用">对话</h2>
        <button onClick={handleNewChat} title="新的独立对话" aria-label="新的独立对话" className="icon-btn hit">
          <PlusIcon className="w-[18px] h-[18px]" />
        </button>
        <button onClick={onCollapse || closeSidebar} className="icon-btn hit"
                title={onCollapse ? '收起列表' : '关闭'} aria-label={onCollapse ? '收起列表' : '关闭'}>
          {onCollapse ? <SidebarIcon className="w-[17px] h-[17px]" /> : <XIcon className="w-4 h-4" />}
        </button>
      </div>
      <div className="px-3 pb-1.5">
        <div className="relative">
          <SearchIcon className="absolute left-2.5 top-1/2 -translate-y-1/2 w-3.5 h-3.5 text-ink4 pointer-events-none" />
          <input
            type="text"
            value={searchQuery}
            ref={searchInputRef}
            onChange={e => setSearchQuery(e.target.value)}
            onKeyDown={onSearchKeyDown}
            placeholder="筛选标题和内容"
            aria-label="搜索对话"
            className="w-full h-8 text-[13px] pl-8 pr-7 rounded-lg bg-wash border border-transparent outline-none focus:bg-raised focus:border-line2 transition-colors placeholder:text-ink4 text-ink"
          />
          {searchQuery && (
            <button onClick={() => setSearchQuery('')} aria-label="清除搜索"
                    className="absolute right-2 top-1/2 -translate-y-1/2 text-ink3 hover:text-ink">
              <XIcon className="w-3.5 h-3.5" />
            </button>
          )}
        </div>
      </div>

      {selected.size > 0 && (
        <SelectionBar
          count={selected.size}
          visibleCount={rowIds().length}
          inArchive={inArchive}
          anyFiled={selectedConvs.some(c => c.project_id)}
          runningCount={selectedConvs.filter(c => c.running).length}
          confirming={confirmDelete}
          busy={busy}
          onConfirming={setConfirmDelete}
          onSelectAll={() => setSelected(new Set(rowIds()))}
          onClear={clearSelection}
          onArchive={toArchive => setArchived(orderedSelection(), toArchive)}
          onMove={pid => moveTo(orderedSelection(), pid)}
          onDelete={deleteSelected}
        />
      )}

      {/* Conversation List */}
      <div ref={listRef} className="flex-1 overflow-y-auto min-h-0 flex flex-col" data-sidebar-list>
        <div className="flex-1">
          {inArchive ? (
            <div>
              <div className="flex items-center gap-1 px-2 pt-2 pb-1">
                <button onClick={() => setView('list')} aria-label="返回对话列表"
                        className="w-7 h-7 flex items-center justify-center rounded-lg text-ink3 hover:text-ink hover:bg-wash2">
                  <ChevronLeftIcon className="w-4 h-4" />
                </button>
                <span className="text-xs font-medium text-ink">已归档</span>
                <span className="text-xs text-ink3 num">· {archived.length}</span>
              </div>
              <p className="px-4 pb-2 text-xs leading-relaxed text-ink3">
                归档的对话不在列表里显示，仍可搜索和打开；有新消息或研究完成时会自动回到列表。
              </p>
              {archived.length === 0 ? (
                <div className="text-center py-8 text-xs text-ink3">没有已归档的对话</div>
              ) : (
                <div className="space-y-0.5 px-2 pb-2">
                  {archived.map(conv => (
                    <ConversationItem key={conv.id} conv={conv}
                                      projectName={conv.project_id ? projectNames[conv.project_id] : undefined} />
                  ))}
                </div>
              )}
            </div>
          ) : (
            <>
              {!searching && <ProjectsSection convsByProject={convsByProject} onNavigate={closeSidebar} />}
              {conversationsLoading && conversations.length === 0 ? (
                <div className="space-y-2 px-3 py-1">
                  {[1, 2, 3, 4, 5].map(i => (
                    <div key={i} className="h-9 rounded-lg bg-wash2 animate-pulse" />
                  ))}
                </div>
              ) : listedCount === 0 || (!searching && !hasResults) ? (
                <div className="text-center py-8 text-xs text-ink3">
                  {listedCount === 0 ? '暂无对话记录' : '对话都已归档'}
                </div>
              ) : showServerResults ? (
                <SearchResults results={search.results} q={trimmedQuery} activeId={activeId} onOpen={handleOpenHit}
                               projectNames={projectNames}
                               onKeyNav={(e) => {
                                 if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(e.key)) return;
                                 e.preventDefault();
                                 moveFocus(e.currentTarget, e.key);
                               }} />
              ) : !hasResults && !search.loading ? (
                <div className="text-center py-8 text-xs text-ink3">
                  无匹配对话
                </div>
              ) : (
                <>
                  {trimmedQuery.length >= SEARCH_MIN_CHARS && (search.loading || search.error) && (
                    <div className="flex items-center gap-1.5 px-4 pt-1 pb-1.5 text-xs text-ink3">
                      {search.loading
                        ? <><LoaderIcon className="w-3 h-3 animate-spin-slow" />正在搜索对话内容…</>
                        : '内容搜索失败，仅显示标题匹配'}
                    </div>
                  )}
                  {pinnedConvs.length > 0 && (
                    <ConversationGroup label="置顶" convs={pinnedConvs}
                                       projectNames={projectNames} showArchived={searching} />
                  )}
                  {groupedConvs.map(group => (
                    <ConversationGroup
                      key={group.key} label={GROUP_LABELS[group.key]} convs={group.convs}
                      projectNames={projectNames} showArchived={searching}
                    />
                  ))}
                </>
              )}
              {!searching && archived.length > 0 && (
                <div className="px-2 pt-3 pb-2">
                  <button onClick={() => setView('archive')}
                          className="w-full flex items-center gap-2 px-3 py-2 rounded-xl text-xs text-ink2 hover:bg-wash hover:text-ink transition-colors">
                    <ArchiveIcon className="w-3.5 h-3.5" />
                    <span className="flex-1 text-left">已归档</span>
                    <span className="text-xs num text-ink3">{archived.length}</span>
                    <ChevronRightIcon className="w-3 h-3 text-ink4" />
                  </button>
                </div>
              )}
            </>
          )}
        </div>
        {!inArchive && <DropDock anyFiled={dragFiled} />}
      </div>

      {notice && (
        <div role="status"
             className={`mx-3 mb-2 flex items-center gap-2 px-3 py-2 rounded-xl text-xs animate-fade-in-up ${
               notice.tone === 'error'
                 ? 'bg-bad-wash text-bad border border-bad/30'
                 : 'bg-solid text-onsolid'}`}>
          <span className="flex-1 min-w-0 truncate" title={notice.text}>{notice.text}</span>
          {notice.undo && (
            <button onClick={notice.undo}
                    className={`flex-shrink-0 font-semibold ${notice.tone === 'error' ? 'text-bad' : 'underline underline-offset-2'}`}>
              撤销
            </button>
          )}
          <button onClick={() => setNotice(null)} aria-label="关闭提示" className="flex-shrink-0 opacity-60 hover:opacity-100">
            <XIcon className="w-3 h-3" />
          </button>
        </div>
      )}

    </SidebarListContext.Provider>
  );
}

// ── Navigation: the rail, and the 对话 section's list beside it ─────────────

export default function Sidebar() {
  const fetchConversations = useChatStore(s => s.fetchConversations);
  const { mobileSidebarOpen, setMobileSidebarOpen } = useResponsiveContext();
  const section = useSection();
  const [collapsed, setCollapsedState] = useState(() => {
    try { return localStorage.getItem(COLLAPSED_KEY) === '1'; } catch { return false; }
  });
  const setCollapsed = useCallback((v: boolean) => {
    try { localStorage.setItem(COLLAPSED_KEY, v ? '1' : '0'); } catch { /* ignore */ }
    setCollapsedState(v);
  }, []);
  const { width, dragging, handleProps } = useSidebarWidth();
  const conversations = useChatStore(s => s.conversations);

  const fetchProjects = useProjectStore(s => s.fetchProjects);
  useEffect(() => { fetchConversations(); fetchProjects(); }, [fetchConversations, fetchProjects]);

  // The list belongs to its section: everywhere else the page has the room.
  const inChat = section === 'chat';
  const showList = inChat && !collapsed;

  // Publish the space the navigation takes (0 below md:, where it is a tab
  // bar): the right-side panels reserve it when clamping their own width.
  useEffect(() => {
    const mq = window.matchMedia('(min-width: 768px)');
    const publish = () => {
      const w = !mq.matches ? 0 : RAIL_WIDTH + (showList ? width : 0);
      document.documentElement.style.setProperty('--sidebar-width', `${w}px`);
    };
    publish();
    mq.addEventListener('change', publish);
    return () => mq.removeEventListener('change', publish);
  }, [showList, width]);
  // The expand button floats over the chat header: its title makes room (index.css).
  useEffect(() => {
    document.documentElement.toggleAttribute('data-list-collapsed', inChat && collapsed);
  }, [inChat, collapsed]);
  // Once a drag settles (or the list toggles), let width-clamping listeners
  // (the right-side panels) re-clamp against the new room.
  useEffect(() => {
    if (!dragging) window.dispatchEvent(new Event('resize'));
  }, [dragging, showList]);

  // Unread results: the conversation on screen is seen. Covers opening it,
  // a result landing while it is open (list refresh), and coming back to a
  // hidden tab. Lives here, not in SidebarContent, which is mounted twice
  // (drawer) or not at all (other sections).
  const onChat = !!useMatch('/chat/:id');
  const currentConversationId = useChatStore(s => s.currentConversationId);
  const currentUnread = useChatStore(s => !!s.conversations.find(c => c.id === s.currentConversationId)?.unread);
  useEffect(() => {
    if (!onChat || !currentConversationId) return;
    const check = () => {
      if (document.visibilityState !== 'visible') return;
      const st = useChatStore.getState();
      if (st.conversations.some(c => c.id === currentConversationId && c.unread)) st.markSeen(currentConversationId);
    };
    check();
    document.addEventListener('visibilitychange', check);
    return () => document.removeEventListener('visibilitychange', check);
  }, [onChat, currentConversationId, currentUnread]);

  // Runs continue in the background after the user leaves a conversation;
  // the live event stream announces when one ends (useLiveSync). Without it
  // (disconnected, or an older backend), poll while any is still going so
  // its spinner clears and the new title/order lands.
  const anyRunning = conversations.some(c => c.running);
  const live = useLiveStore(s => s.live);
  useEffect(() => {
    if (!anyRunning || live) return;
    const t = setInterval(() => { fetchConversations(); }, 8000);
    return () => clearInterval(t);
  }, [anyRunning, live, fetchConversations]);

  // Lock body scroll when mobile drawer is open
  useEffect(() => {
    document.body.style.overflow = mobileSidebarOpen ? 'hidden' : '';
    return () => { document.body.style.overflow = ''; };
  }, [mobileSidebarOpen]);

  return (
    <>
      {mobileSidebarOpen && (
        <div className="md:hidden fixed inset-0 z-40" onClick={() => setMobileSidebarOpen(false)}>
          <div className="absolute inset-0 bg-black/40 animate-fade-in" />
          <div
            className="absolute inset-y-0 left-0 w-[300px] max-w-[86vw] bg-panel flex flex-col h-full shadow-2xl animate-slide-in-left"
            onClick={e => e.stopPropagation()}
          >
            <SidebarContent onClose={() => setMobileSidebarOpen(false)} />
          </div>
        </div>
      )}

      <Rail />
      {showList && (
        <div className="hidden md:flex relative flex-shrink-0 border-r border-line bg-panel flex-col h-full" style={{ width }}>
          <SidebarContent onCollapse={() => setCollapsed(true)} />
          <SidebarResizeHandle dragging={dragging} {...handleProps} />
        </div>
      )}
      {inChat && collapsed && (
        <button onClick={() => setCollapsed(false)} title="展开对话列表" aria-label="展开对话列表"
                className="hidden md:inline-flex icon-btn absolute z-20 top-2.5" style={{ left: RAIL_WIDTH + 8 }}>
          <SidebarIcon className="w-[17px] h-[17px]" />
        </button>
      )}
    </>
  );
}
