/**
 * ⌘K: go anywhere, find anything. Empty, it lists the places and what was
 * touched last; typed into, it filters them and searches every conversation —
 * the main line, tasks and independent chats — by title and by what was said
 * (the same server search the list panel uses). Enter opens the first hit at
 * its turn.
 */
import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { createPortal } from 'react-dom';
import { useNavigate } from 'react-router-dom';
import { openNewChat, useChatStore } from '../../store/chatStore';
import { useJavisStore } from '../../store/javisStore';
import { useThemeStore, resolveTheme } from '../../store/themeStore';
import { useTaskStore } from '../../store/taskStore';
import { useConversationSearch, SEARCH_MIN_CHARS } from '../../hooks/useConversationSearch';
import { emptyDraft } from '../../utils/schedule';
import { turnLabel } from '../../utils/turns';
import Highlight from '../markdown/Highlight';
import { TaskStatusIcon } from '../javis/JavisTasks';
import { ClockIcon, ListChecksIcon, LoaderIcon, MessageIcon, MoonIcon, PlusIcon, SearchIcon, SunIcon } from '../icons';
import { IS_MAC } from '../sidebar/utils';
import { usePlaces } from './Rail';
import { usePaletteStore } from './paletteStore';

interface Row {
  id: string;
  icon: ReactNode;
  title: ReactNode;
  sub?: ReactNode;
  note?: string;
  run: () => void;
}
interface Group { label: string; rows: Row[] }

const RECENT = 6;

function Palette() {
  const close = usePaletteStore(s => s.close);
  const navigate = useNavigate();
  const { main, tools } = usePlaces();
  const conversations = useChatStore(s => s.conversations);
  const tasks = useJavisStore(s => s.tasks);
  const mainlineId = useJavisStore(s => s.mainlineId);
  const setMode = useThemeStore(s => s.setMode);
  const mode = useThemeStore(s => s.mode);
  const [input, setInput] = useState('');
  const [active, setActive] = useState(0);
  const listRef = useRef<HTMLDivElement>(null);
  const q = input.trim();
  const ql = q.toLowerCase();
  const search = useConversationSearch(input);
  const serverReady = q.length >= SEARCH_MIN_CHARS && search.query === q && !search.error;

  const groups = useMemo<Group[]>(() => {
    const go = (to: string, state?: unknown) => () => { close(); navigate(to, state ? { state } : undefined); };
    const dark = resolveTheme(mode) === 'dark';
    const actions: (Row & { key: string })[] = [
      { id: 'new', key: '新独立对话 new chat', icon: <PlusIcon className="w-4 h-4" />, title: '新的独立对话', run: () => { close(); openNewChat(navigate); } },
      { id: 'sched', key: '新建定时任务 schedule', icon: <ClockIcon className="w-4 h-4" />, title: '新建定时任务',
        run: () => { close(); navigate('/tasks'); useTaskStore.getState().openEditor({ draft: emptyDraft() }); } },
      { id: 'theme', key: '切换主题 深色 浅色 theme dark light', icon: dark ? <SunIcon className="w-4 h-4" /> : <MoonIcon className="w-4 h-4" />,
        title: dark ? '切到浅色' : '切到深色', run: () => { close(); setMode(dark ? 'light' : 'dark'); } },
    ];
    const places = [...main, ...tools].map(p => ({
      id: `go-${p.key}`, key: `${p.label} ${p.title}`,
      icon: <span className="scale-[.85]">{p.icon}</span>, title: p.key === 'home' ? 'Javis 主线' : p.title.split('：')[0].split(' · ')[0], run: go(p.to),
    }));
    const match = (key: string) => !q || key.toLowerCase().includes(ql);
    const iconOf = (id: string, taskStatus?: string | null) => {
      if (id === mainlineId) return main.find(p => p.key === 'home')?.icon ?? <MessageIcon className="w-4 h-4" />;
      const t = tasks.find(x => x.conversation_id === id);
      if (t) return <TaskStatusIcon status={t.status} className="w-4 h-4" />;
      return taskStatus ? <ListChecksIcon className="w-4 h-4" /> : <MessageIcon className="w-4 h-4" />;
    };
    const out: Group[] = [];
    if (!q) {
      const recent = conversations.filter(c => !c.archived && c.id !== mainlineId).slice()
        .sort((a, b) => (b.updated_at || '').localeCompare(a.updated_at || '')).slice(0, RECENT);
      out.push({ label: '最近', rows: recent.map(c => ({
        id: c.id, icon: iconOf(c.id, c.javis_task_id), title: c.title || '新对话',
        note: c.javis_task_id ? '任务' : undefined, run: go(`/chat/${c.id}`),
      })) });
    } else if (serverReady) {
      out.push({ label: `对话里找到 ${search.results.length} 处`, rows: search.results.map(r => {
        const h = r.hits[0];
        const event = h && h.source === 'event' && h.head
          ? turnLabel({ id: '', role: 'user', content: h.head, segments: [], filesUrl: {}, picsUrl: [], isStreaming: false, source: 'event' }).text
          : null;
        return {
          id: r.conversation_id, icon: iconOf(r.conversation_id, r.task_status),
          title: <Highlight text={r.kind === 'mainline' ? 'Javis 主线' : r.title || '新对话'} q={r.title_hit ? q : ''} />,
          sub: h ? <Highlight text={event ?? h.snippet} q={q} /> : undefined,
          note: r.archived ? '已归档' : r.kind === 'task' ? '任务' : undefined,
          run: go(`/chat/${r.conversation_id}`, h ? { jumpTurn: h.turn } : undefined),
        };
      }) });
    } else {
      const local = conversations.filter(c => (c.title || '').toLowerCase().includes(ql)).slice(0, 12);
      out.push({ label: '对话', rows: local.map(c => ({
        id: c.id, icon: iconOf(c.id, c.javis_task_id), title: <Highlight text={c.title || '新对话'} q={q} />,
        note: c.javis_task_id ? '任务' : undefined, run: go(`/chat/${c.id}`),
      })) });
    }
    const goRows = places.filter(p => match(p.key));
    const doRows = actions.filter(a => match(a.key));
    // Typing a place's name should land on it; typing words should land on a conversation.
    const exact = q && [...goRows, ...doRows].some(r => r.key.toLowerCase().split(' ').some(w => w.startsWith(ql)));
    const nav: Group[] = [{ label: '前往', rows: goRows }, { label: '操作', rows: doRows }];
    return (exact ? [...nav, ...out] : [...out, ...nav]).filter(g => g.rows.length);
  }, [q, ql, serverReady, search.results, conversations, tasks, mainlineId, main, tools, mode, close, navigate, setMode]);

  const flat = useMemo(() => groups.flatMap(g => g.rows), [groups]);
  useEffect(() => { setActive(0); }, [q, serverReady]);
  useEffect(() => {
    listRef.current?.querySelector('[data-active="true"]')?.scrollIntoView({ block: 'nearest' });
  }, [active]);

  const onKeyDown = (e: React.KeyboardEvent) => {
    if (e.nativeEvent.isComposing) return;
    if (e.key === 'Escape') { e.preventDefault(); close(); }
    else if (e.key === 'ArrowDown') { e.preventDefault(); setActive(i => Math.min(flat.length - 1, i + 1)); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); setActive(i => Math.max(0, i - 1)); }
    else if (e.key === 'Enter') { e.preventDefault(); flat[active]?.run(); }
  };

  let i = -1;
  return createPortal(
    <div className="fixed inset-0 z-[70] bg-black/30 animate-fade-in flex justify-center items-start px-3 pt-[12vh]" onMouseDown={close}>
      <div role="dialog" aria-label="搜索与跳转" data-testid="palette" onMouseDown={e => e.stopPropagation()}
           className="w-full max-w-[600px] max-h-[68vh] flex flex-col overflow-hidden bg-raised border border-line rounded-2xl shadow-2xl">
        <div className="flex items-center gap-3 px-4 h-[52px] border-b border-line flex-shrink-0">
          {search.loading ? <LoaderIcon className="w-[18px] h-[18px] text-ink3 animate-spin-slow" /> : <SearchIcon className="w-[18px] h-[18px] text-ink3" />}
          <input autoFocus value={input} onChange={e => setInput(e.target.value)} onKeyDown={onKeyDown} maxLength={100}
                 placeholder="找一段对话、一件任务，或去哪里" aria-label="搜索与跳转"
                 className="flex-1 min-w-0 bg-transparent outline-none text-[15px] placeholder:text-ink4" />
          <kbd className="hidden md:block text-[11px] text-ink4 font-sans">Esc</kbd>
        </div>
        <div ref={listRef} className="flex-1 overflow-y-auto scrollbar-thin p-1.5">
          {groups.map(g => (
            <div key={g.label} className="mb-1">
              <div className="px-2.5 pt-2 pb-1 text-xs text-ink3">{g.label}</div>
              {g.rows.map(r => {
                i += 1;
                const on = i === active;
                const index = i;
                return (
                  <button key={r.id} data-active={on} onClick={r.run} onMouseMove={() => setActive(index)}
                          className={`w-full flex items-center gap-3 px-2.5 py-2 rounded-lg text-left ${on ? 'bg-wash' : ''}`}>
                    <span className="w-5 flex justify-center text-ink3 flex-shrink-0">{r.icon}</span>
                    <span className="flex-1 min-w-0">
                      <span className="block truncate text-sm text-ink">{r.title}</span>
                      {r.sub && <span className="block truncate text-xs text-ink3 mt-0.5">{r.sub}</span>}
                    </span>
                    {r.note && <span className="text-xs text-ink3 flex-shrink-0">{r.note}</span>}
                  </button>
                );
              })}
            </div>
          ))}
          {!flat.length && <p className="py-10 text-center text-sm text-ink3">{search.loading ? '正在找…' : `没有找到「${q}」`}</p>}
        </div>
      </div>
    </div>,
    document.body,
  );
}

export default function CommandPalette() {
  const shown = usePaletteStore(s => s.shown);
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (!(e.metaKey || e.ctrlKey) || e.shiftKey || e.altKey || e.key.toLowerCase() !== 'k') return;
      if (!IS_MAC && e.metaKey) return;
      e.preventDefault();
      usePaletteStore.getState().toggle();
    };
    document.addEventListener('keydown', onKey);
    return () => { document.removeEventListener('keydown', onKey); usePaletteStore.getState().close(); };
  }, []);
  return shown ? <Palette /> : null;
}
