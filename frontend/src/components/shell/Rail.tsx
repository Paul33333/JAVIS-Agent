/**
 * The rail: seven places, always in the same spot. What each one needs to say
 * is said by a mark on it: a count for notices and results, a running light.
 * The lists that used to live here belong to their own sections now.
 */
import { useEffect, type ReactNode } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import { useChatStore } from '../../store/chatStore';
import { useJavisStore } from '../../store/javisStore';
import { useTaskStore } from '../../store/taskStore';
import JavisMark, { STATE_LABEL, useJavisReady, useJavisState } from '../javis/JavisMark';
import UserMenu from '../sidebar/UserMenu';
import { BrainIcon, ClockIcon, ListChecksIcon, MessageIcon, PlugIcon, PuzzleIcon, SearchIcon } from '../icons';
import { useSection, type Section } from './sections';
import { usePaletteStore } from './paletteStore';
import { IS_MAC } from '../sidebar/utils';

export const RAIL_WIDTH = 68;

export interface Place {
  key: Section;
  label: string;
  to: string;
  icon: ReactNode;
  title: string;
  badge?: { text?: string; tone: 'accent' | 'warn' | 'ok' | 'bad' } | null;
  /** The mark carries its status light top right: the count goes below it. */
  badgeLow?: boolean;
}

const ICON = 'w-[19px] h-[19px]';

let last = '/new';
/** Where 对话 leads: the independent chat (or project) last open here, as long
    as it exists; from inside the section, a new one. */
function useLastChat(): string {
  const { pathname } = useLocation();
  const section = useSection();
  const exists = useChatStore(s => !last.startsWith('/chat/') || s.conversations.some(c => c.id === last.slice('/chat/'.length)));
  useEffect(() => {
    if (section === 'chat' && (pathname.startsWith('/chat/') || pathname.startsWith('/projects/'))) last = pathname;
  }, [section, pathname]);
  return section === 'chat' || !exists ? '/new' : last;
}

/** The places this account has, with what they say right now. */
export function usePlaces(): { main: Place[]; tools: Place[] } {
  const mainlineId = useJavisStore(s => s.mainlineId);
  const unreadNotices = useJavisStore(s => s.unread.length);
  const waiting = useJavisStore(s => s.summary?.waiting?.length ?? 0);
  const running = useJavisStore(s => (s.summary?.tasks_running ?? 0) + (s.summary?.tasks_queued ?? 0));
  const ready = useJavisReady();
  const state = useJavisState() ?? 'idle';
  const inbox = useTaskStore(s => s.inbox.unread_count);
  const scheduledRunning = useTaskStore(s => s.inbox.running.length);
  const chatUnread = useChatStore(s => s.conversations.some(c => c.unread && !c.archived && !c.javis_task_id
    && c.id !== mainlineId && c.id !== s.currentConversationId));
  const lastChat = useLastChat();
  const main: Place[] = [];
  if (mainlineId) {
    main.push({
      key: 'home', label: 'Javis', to: `/chat/${mainlineId}`,
      icon: <JavisMark size={24} state={state} />,
      title: `Javis 主线 · ${STATE_LABEL[state]}${unreadNotices ? ` · ${unreadNotices} 条新通知` : ''}`,
      badge: unreadNotices ? { text: unreadNotices > 99 ? '99+' : String(unreadNotices), tone: 'warn' } : null,
      badgeLow: true,
    }, {
      key: 'back', label: '后台', to: '/javis', icon: <ListChecksIcon className={ICON} />,
      title: `后台：任务、盯梢、跟进、通知${waiting ? ` · ${waiting} 件等你` : ''}${ready ? ` · ${ready} 个结果未看` : ''}${running ? ` · ${running} 个在办` : ''}`,
      badge: waiting ? { text: String(waiting), tone: 'warn' } : ready ? { text: String(ready), tone: 'ok' }
        : running ? { tone: 'accent' } : null,
    });
  }
  main.push({
    key: 'schedule', label: '定时任务', to: '/tasks', icon: <ClockIcon className={ICON} />,
    title: `定时任务${scheduledRunning ? ` · ${scheduledRunning} 个运行中` : ''}${inbox ? ` · ${inbox} 条新结果` : ''}`,
    badge: inbox ? { text: inbox > 99 ? '99+' : String(inbox), tone: 'accent' } : scheduledRunning ? { tone: 'accent' } : null,
  }, {
    key: 'chat', label: '对话', to: lastChat, icon: <MessageIcon className={ICON} />,
    title: '独立对话：不进主线，它不会跟进或提醒；记忆照常共用',
    badge: chatUnread ? { tone: 'accent' } : null,
  });
  const tools: Place[] = [
    { key: 'memory', label: '记忆', to: '/memory', icon: <BrainIcon className={ICON} />, title: '长期记忆' },
    { key: 'skills', label: '技能', to: '/skills', icon: <PuzzleIcon className={ICON} />, title: '技能' },
    { key: 'connectors', label: '连接器', to: '/connectors', icon: <PlugIcon className={ICON} />, title: '连接器' },
  ];
  return { main, tools };
}

const TONE = { accent: 'bg-accent text-page', warn: 'bg-warn text-page', ok: 'bg-ok text-page', bad: 'bg-bad text-page' };

export function PlaceBadge({ badge, low }: { badge: Place['badge']; low?: boolean }) {
  if (!badge) return null;
  return badge.text
    ? <span className={`absolute ${low ? 'top-[calc(50%-1px)] left-[calc(50%+10px)]' : '-top-1 left-[58%]'} min-w-[16px] h-4 px-1 rounded-full text-[10px] font-semibold leading-4 text-center num ring-2 ring-panel ${TONE[badge.tone]}`}>{badge.text}</span>
    : <span className={`absolute -top-0.5 left-[64%] w-2 h-2 rounded-full ring-2 ring-panel ${TONE[badge.tone]} ${badge.tone === 'accent' ? 'animate-pulse-dot' : ''}`} />;
}

function Item({ place, active, onClick }: { place: Place; active: boolean; onClick: () => void }) {
  return (
    <button onClick={onClick} title={place.title} aria-label={place.title} aria-current={active ? 'page' : undefined}
            className={`group w-full flex flex-col items-center gap-1 py-1.5 rounded-xl transition-colors ${
              active ? 'text-ink' : 'text-ink3 hover:text-ink'}`}>
      <span className={`relative flex items-center justify-center w-11 h-8 rounded-lg transition-colors ${
        active ? 'bg-wash2' : 'group-hover:bg-wash'}`}>
        {place.icon}
        <PlaceBadge badge={place.badge} low={place.badgeLow} />
      </span>
      <span className={`text-[11px] leading-none ${active ? 'font-semibold' : ''}`}>{place.label}</span>
    </button>
  );
}

export default function Rail() {
  const navigate = useNavigate();
  const section = useSection();
  const { main, tools } = usePlaces();
  return (
    <nav aria-label="主导航" data-testid="rail"
         className="hidden md:flex flex-col items-center flex-shrink-0 h-full bg-panel border-r border-line py-3"
         style={{ width: RAIL_WIDTH }}>
      {/* A short window scrolls the places, never the account menu away. */}
      <div className="flex-1 min-h-0 w-full overflow-y-auto overflow-x-hidden [scrollbar-width:none] [&::-webkit-scrollbar]:hidden pt-1">
      <div className="w-full px-1.5 space-y-1.5" data-testid="javis-nav">
        {main.map(p => <Item key={p.key} place={p} active={section === p.key} onClick={() => navigate(p.to)} />)}
      </div>
      <div className="w-full px-1.5 mt-4 pt-4 space-y-1.5 border-t border-line">
        {tools.map(p => <Item key={p.key} place={p} active={section === p.key} onClick={() => navigate(p.to)} />)}
      </div>
      </div>
      <div className="flex-shrink-0 pt-2 flex flex-col items-center gap-1.5">
        <button onClick={() => usePaletteStore.getState().open()} title={`搜索与跳转（${IS_MAC ? '⌘' : 'Ctrl+'}K）`} aria-label="搜索与跳转"
                className="icon-btn w-10 h-9"><SearchIcon className="w-[18px] h-[18px]" /></button>
        <UserMenu mini />
      </div>
    </nav>
  );
}
