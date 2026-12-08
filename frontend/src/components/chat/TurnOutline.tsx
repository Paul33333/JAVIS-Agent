/**
 * Turn outline: jump between a conversation's questions, and see which one you
 * are reading (scrollspy).
 *
 * At lg it floats over the chat column and takes no width from it: a card when
 * the gutter beside the transcript can hold one, otherwise a rail of ticks that
 * opens as a card on hover. The user can pin either. It sits inside the column,
 * not fixed to the viewport, so the sidebar and the right-side panels simply
 * move it along. Below lg it is a FAB and a bottom sheet.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  activeTurnIndex, deriveTurns, groupTurns, isOwnTurn, outlineMode, startsNewDay, turnLabel,
} from '../../utils/turns';
import type { OutlinePref, Turn, TurnGroup, TurnLabel } from '../../utils/turns';
import { formatMessageTimeFull } from '../../utils/messageTime';
import { useShallow } from 'zustand/react/shallow';
import { useChatStore } from '../../store/chatStore';
import { olderTurnMessage } from '../../store/chat/conversationPage';
import { BlockIcon } from '../javis/JavisEventCards';
import { ChevronRightIcon, ListIcon, UserIcon } from '../icons';

interface TurnOutlineProps {
  isStreaming: boolean;
  /** A right-side panel is open: the column is narrow, so only the rail shows. */
  panelOpen: boolean;
  /** The chat column: positions the outline, and holds the scrollport. */
  container: HTMLElement | null;
}

/** A single turn has nothing to navigate. */
const MIN_TURNS = 2;
const PREF_KEY = 'dra-turn-outline';
/** "Only my turns" (javis.md §P3.30), remembered per browser. */
const OWN_KEY = 'dra-turn-outline-own';
const CARD_WIDTH = 192;
/** Card, its margin from the edge, and the column-width handle beside the text. */
const GUTTER_NEEDED = CARD_WIDTH + 12 + 36;
/** A question counts as being read once it is above this share of the view. */
const ANCHOR_RATIO = 0.35;
/** Space kept above a question after a jump. */
const JUMP_MARGIN = 12;
const PEEK_CLOSE_MS = 180;

function readPref(): OutlinePref {
  try {
    const value = localStorage.getItem(PREF_KEY);
    return value === 'open' || value === 'closed' ? value : null;
  } catch {
    return null;
  }
}

function savePref(pref: OutlinePref): void {
  try {
    if (pref) localStorage.setItem(PREF_KEY, pref);
    else localStorage.removeItem(PREF_KEY);
  } catch { /* private mode: it just will not be remembered */ }
}

function useOwnOnly(): [boolean, () => void] {
  const [own, setOwn] = useState(() => {
    try { return localStorage.getItem(OWN_KEY) === '1'; } catch { return false; }
  });
  const toggle = () => setOwn(v => {
    try { if (v) localStorage.removeItem(OWN_KEY); else localStorage.setItem(OWN_KEY, '1'); } catch { /* not remembered */ }
    return !v;
  });
  return [own, toggle];
}

/** What the rows need, shared by the card, the rail and the sheet. Labels are
    computed once per set of turns: an event turn's text is parsed, and the
    rows re-render on every scrollspy change. */
interface OutlineData {
  turns: Turn[];
  labels: TurnLabel[];
  groups: TurnGroup[];
  /** Some turns are not the owner's: the filter is worth offering. */
  hasOthers: boolean;
  ownOnly: boolean;
  toggleOwn: () => void;
}

/** Which turn is being read, and a jump that holds its highlight on the way. */
function useScrollSpy(container: HTMLElement | null, turns: Turn[], enabled: boolean) {
  const [active, setActive] = useState(-1);
  const [atBottom, setAtBottom] = useState(true);
  const lockUntil = useRef(0);
  const turnsRef = useRef(turns);
  turnsRef.current = turns;
  const ids = turns.map(t => t.userMessage.id).join();

  const scrollport = useCallback(
    () => container?.querySelector<HTMLElement>('.chat-scroll') ?? null, [container]);

  useEffect(() => {
    const root = scrollport();
    if (!enabled || !root) return;
    let frame = 0;
    const measure = () => {
      frame = 0;
      const rootBox = root.getBoundingClientRect();
      const tops = turnsRef.current.map((t) => {
        const el = document.getElementById(`turn-${t.userMessage.id}`);
        return el ? el.getBoundingClientRect().top - rootBox.top : null;
      });
      const bottom = root.scrollHeight - root.scrollTop - root.clientHeight < 4;
      setAtBottom(bottom);
      setActive(activeTurnIndex(tops, root.clientHeight * ANCHOR_RATIO, bottom));
    };
    const onScroll = () => {
      // A jump animates through the turns between: keep its target lit until
      // the scrolling stops. The highlight then stays on what was clicked,
      // even if the page could not bring that question all the way up.
      const now = performance.now();
      if (now < lockUntil.current) {
        lockUntil.current = Math.max(lockUntil.current, now + 120);
        return;
      }
      if (!frame) frame = requestAnimationFrame(measure);
    };
    root.addEventListener('scroll', onScroll, { passive: true });
    frame = requestAnimationFrame(measure);
    return () => {
      root.removeEventListener('scroll', onScroll);
      if (frame) cancelAnimationFrame(frame);
    };
  }, [scrollport, enabled, ids]);

  const jumpTo = useCallback((index: number, instant = false) => {
    const root = scrollport();
    const turn = turnsRef.current[index];
    const el = turn && document.getElementById(`turn-${turn.userMessage.id}`);
    if (!root || !turn) return;
    if (!el) {
      // Not loaded yet (before the page's turns): load back to it, then go.
      const dbId = turn.userMessage.dbId;
      if (dbId == null) return;
      setActive(index);
      void useChatStore.getState().loadThrough(dbId).then(ok => {
        // Instantly: the turns it loaded put it far above.
        if (ok) requestAnimationFrame(() => requestAnimationFrame(() => jumpTo(index, true)));
      });
      return;
    }
    const reduced = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
    lockUntil.current = performance.now() + 800;
    setActive(index);
    root.scrollTo({
      top: root.scrollTop + el.getBoundingClientRect().top - root.getBoundingClientRect().top - JUMP_MARGIN,
      behavior: reduced || instant ? 'auto' : 'smooth',
    });
  }, [scrollport]);

  return { active, jumpTo, atBottom };
}

/** Can the gutter beside the transcript hold the card? */
function useGutterFits(container: HTMLElement | null, enabled: boolean): boolean {
  const [fits, setFits] = useState(false);
  useEffect(() => {
    const content = container?.querySelector<HTMLElement>('.chat-scroll')?.parentElement;
    if (!enabled || !container || !content) return;
    const measure = () => {
      const gutter = container.getBoundingClientRect().right - content.getBoundingClientRect().right;
      setFits(gutter >= GUTTER_NEEDED);
    };
    const observer = new ResizeObserver(measure);
    observer.observe(container);
    observer.observe(content); // dragging the column width changes only this
    measure();
    return () => observer.disconnect();
  }, [container, enabled]);
  return fits;
}

/** Bring the active row into view by moving ONLY this list: scrollIntoView
    would also scroll whatever is around it. */
function useKeepActiveVisible(active: number) {
  const listRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const list = listRef.current;
    const row = list?.querySelector<HTMLElement>(`[data-turn-index="${active}"]`);
    if (!list || !row) return;
    const top = row.offsetTop; // relative to the list, which is `relative`
    if (top < list.scrollTop) list.scrollTop = top;
    else if (top + row.offsetHeight > list.scrollTop + list.clientHeight) {
      list.scrollTop = top + row.offsetHeight - list.clientHeight;
    }
  }, [active]);
  return listRef;
}

function Dash({ active }: { active: boolean }) {
  return (
    <span className={`flex-shrink-0 h-0.5 rounded-full transition-all ${
      active ? 'w-4 bg-ink' : 'w-2 bg-line2'
    }`} />
  );
}

function TurnRow({ turn, label, index, active, live, large, onClick }: {
  turn: Turn; label: TurnLabel; index: number; active: boolean; live: boolean; large?: boolean; onClick: () => void;
}) {
  const at = turn.userMessage.createdAt;
  return (
    <button
      type="button"
      data-turn-index={index}
      onClick={onClick}
      title={at != null ? `${formatMessageTimeFull(at)} · ${label.text}` : label.text}
      aria-current={active ? 'location' : undefined}
      className={`w-full flex items-start gap-2 rounded-lg text-left transition-colors ${
        large ? 'px-3 py-2.5 text-sm' : 'px-2 py-1.5 text-xs leading-snug'
      } ${active
        ? 'text-ink font-medium bg-wash'
        : label.event
          ? 'text-ink3 hover:bg-wash hover:text-ink2'
          : 'text-ink2 hover:bg-wash hover:text-ink'
      }`}
    >
      {label.event && (
        <span className={`flex-shrink-0 flex items-center ${large ? 'h-5' : 'h-[1.375em]'}`}>
          <BlockIcon b={label.event} className={large ? 'w-3.5 h-3.5' : 'w-3 h-3'} />
        </span>
      )}
      <span className="flex-1 min-w-0 line-clamp-2 break-words">{label.text}</span>
      <span className={`flex-shrink-0 flex items-center gap-1 ${large ? 'h-5' : 'h-[1.375em]'}`}>
        {live && <span className="w-1.5 h-1.5 rounded-full bg-accent animate-pulse-dot" />}
        <Dash active={active} />
      </span>
    </button>
  );
}

/** The rows, under their day once the conversation spans several. */
function Rows({ data, active, isStreaming, large, onJump }: {
  data: OutlineData; active: number; isStreaming: boolean; large?: boolean; onJump: (index: number) => void;
}) {
  const last = data.turns.length - 1;
  if (data.groups.length === 0) {
    return <p className="px-2 py-1.5 text-xs text-ink3">还没有你发的消息</p>;
  }
  return (
    <>
      {data.groups.map(g => (
        <div key={`${g.label}-${g.items[0].index}`} className="space-y-0.5">
          {g.label && (
            // Sticky over the rows it heads: opaque, or the row under it shows through.
            <div className={`sticky top-0 z-[1] bg-raised select-none font-medium text-ink3 ${
              large ? 'px-3 pt-2 pb-1 text-xs' : 'px-2 pt-1.5 pb-0.5 text-xs tracking-wide'}`}>
              {g.label}
            </div>
          )}
          {g.items.map(({ turn, index }) => (
            <TurnRow key={turn.userMessage.id} turn={turn} label={data.labels[index]} index={index}
                     active={index === active} large={large}
                     live={isStreaming && index === last} onClick={() => onJump(index)} />
          ))}
        </div>
      ))}
    </>
  );
}

function OwnToggle({ data, large }: { data: OutlineData; large?: boolean }) {
  if (!data.hasOthers) return null;
  return (
    <button type="button" onClick={data.toggleOwn} aria-pressed={data.ownOnly}
            title={data.ownOnly ? '显示全部轮次（含 Javis 的事件轮）' : '只看我发的消息'}
            aria-label="只看我发的消息"
            className={`${iconButton} ${large ? 'w-8 h-8' : ''} ${data.ownOnly
              ? '!text-accent bg-accent/10' : ''}`}>
      <UserIcon className="w-3.5 h-3.5" />
    </button>
  );
}

const iconButton = 'flex-shrink-0 w-6 h-6 flex items-center justify-center rounded-md text-ink3 '
  + 'hover:text-ink hover:bg-wash transition-colors';

function Card({ data, active, isStreaming, onJump, onCollapse, peeking }: {
  data: OutlineData; active: number; isStreaming: boolean; peeking: boolean;
  onJump: (index: number) => void; onCollapse: () => void;
}) {
  const listRef = useKeepActiveVisible(active);
  return (
    <div
      className={`pointer-events-auto flex flex-col max-h-full pop ${peeking ? 'animate-fade-in shadow-lg' : ''}`}
      style={{ width: CARD_WIDTH }}
    >
      <div className="flex items-center gap-1 pl-3 pr-1.5 py-1.5">
        <span className="flex-1 text-xs text-ink3 select-none">
          轮次大纲
        </span>
        <span className="text-xs num text-ink3 select-none">
          {active + 1}/{data.turns.length}
        </span>
        <OwnToggle data={data} />
        <button type="button" onClick={onCollapse} aria-label="收起轮次大纲" title="收起" className={iconButton}>
          <ChevronRightIcon className="w-3.5 h-3.5" />
        </button>
      </div>
      <div ref={listRef} className="relative flex-1 min-h-0 overflow-y-auto px-1 pb-1.5 space-y-0.5">
        <Rows data={data} active={active} isStreaming={isStreaming} onJump={onJump} />
      </div>
    </div>
  );
}

function Rail({ data, active, isStreaming, onJump, onExpand }: {
  data: OutlineData; active: number; isStreaming: boolean; onJump: (index: number) => void; onExpand: () => void;
}) {
  const listRef = useKeepActiveVisible(active);
  const { turns, labels } = data;
  return (
    <div className="pointer-events-auto flex flex-col items-end max-h-full">
      <button type="button" onClick={onExpand} aria-label="展开轮次大纲" title="展开轮次大纲" className={iconButton}>
        <ListIcon className="w-3.5 h-3.5" />
      </button>
      <div ref={listRef}
           className="relative min-h-0 overflow-y-auto [scrollbar-width:none] [&::-webkit-scrollbar]:hidden">
        {turns.map((turn, i) => (
          <button
            key={turn.userMessage.id}
            type="button"
            data-turn-index={i}
            onClick={() => onJump(i)}
            aria-label={`第 ${i + 1} 轮：${labels[i].text}`}
            aria-current={i === active ? 'location' : undefined}
            // A gap where a new day starts; Javis's own turns are fainter.
            className={`flex items-center justify-end gap-0.5 w-6 h-[14px] pr-1 ${startsNewDay(turns, i) ? 'mt-2' : ''} ${
              labels[i].event && i !== active ? 'opacity-40' : ''}`}
          >
            {isStreaming && i === turns.length - 1 && (
              <span className="w-1 h-1 rounded-full bg-accent animate-pulse-dot" />
            )}
            <Dash active={i === active} />
          </button>
        ))}
      </div>
    </div>
  );
}

function Floating({ data, active, isStreaming, panelOpen, fits, onJump }: {
  data: OutlineData; active: number; isStreaming: boolean; panelOpen: boolean; fits: boolean;
  onJump: (index: number) => void;
}) {
  const [pref, setPref] = useState<OutlinePref>(readPref);
  const [peek, setPeek] = useState(false);
  const closeTimer = useRef<ReturnType<typeof setTimeout>>();
  useEffect(() => () => clearTimeout(closeTimer.current), []);

  const choose = (next: OutlinePref) => {
    savePref(next);
    setPref(next);
    setPeek(false);
  };
  const mode = outlineMode(pref, fits, panelOpen);

  return (
    // Between the top bar and the composer, clear of the jump-to-results pill.
    <div
      className="hidden lg:flex absolute right-3 top-14 z-20 items-center pointer-events-none"
      style={{ bottom: 'calc(var(--composer-inset) + 56px)' }}
      onMouseEnter={() => { clearTimeout(closeTimer.current); if (mode === 'rail') setPeek(true); }}
      onMouseLeave={() => { closeTimer.current = setTimeout(() => setPeek(false), PEEK_CLOSE_MS); }}
    >
      {mode === 'card' || peek ? (
        <Card data={data} active={active} isStreaming={isStreaming} onJump={onJump}
              peeking={mode === 'rail'} onCollapse={() => choose('closed')} />
      ) : (
        <Rail data={data} active={active} isStreaming={isStreaming} onJump={onJump}
              onExpand={() => choose('open')} />
      )}
    </div>
  );
}

function MobileUI({ data, active, isStreaming, atBottom, onJump }: {
  data: OutlineData; active: number; isStreaming: boolean; atBottom: boolean; onJump: (index: number) => void;
}) {
  const [drawerOpen, setDrawerOpen] = useState(false);
  const { turns } = data;
  const current = active >= 0 ? active + 1 : turns.length;

  useEffect(() => {
    document.body.style.overflow = drawerOpen ? 'hidden' : '';
    return () => { document.body.style.overflow = ''; };
  }, [drawerOpen]);

  return (
    <>
      {/* Only once the reader has scrolled up into the history: at the
          bottom it floated over the newest content on a phone (a question
          being asked, the answer's last lines) with nothing to navigate to
          that a swipe would not reach (mobile audit, 2026-11-12). */}
      {!atBottom && (
      <button
        onClick={() => setDrawerOpen(true)}
        aria-label={`轮次导航：第 ${current} 轮，共 ${turns.length} 轮`}
        className="above-composer fixed right-4 z-30 lg:hidden h-9 min-w-[44px] px-2.5 rounded-full shadow-md
                   bg-raised/95 border border-line backdrop-blur
                   text-ink2 flex items-center justify-center text-xs font-semibold num
                   hover:bg-wash active:scale-95 transition-all"
      >
        {current}/{turns.length}
      </button>
      )}

      {drawerOpen && (
        <div className="fixed inset-0 z-40 lg:hidden" onClick={() => setDrawerOpen(false)}>
          <div className="absolute inset-0 bg-black/30" />
          <div
            className="absolute bottom-0 left-0 right-0 max-h-[60vh] bg-raised rounded-t-2xl shadow-2xl flex flex-col animate-slide-up"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex justify-center pt-2 pb-1">
              <div className="w-8 h-1 rounded-full bg-line2" />
            </div>
            <div className="flex items-center px-4 py-2 border-b border-line">
              <span className="flex-1 text-sm font-semibold text-ink2">轮次大纲</span>
              <OwnToggle data={data} large />
            </div>
            <SheetList data={data} active={active} isStreaming={isStreaming}
                       onJump={(i) => { onJump(i); setDrawerOpen(false); }} />
          </div>
        </div>
      )}
    </>
  );
}

function SheetList({ data, active, isStreaming, onJump }: {
  data: OutlineData; active: number; isStreaming: boolean; onJump: (index: number) => void;
}) {
  const listRef = useKeepActiveVisible(active);
  return (
    <div ref={listRef} className="relative flex-1 overflow-y-auto px-2 py-2 space-y-0.5">
      <Rows data={data} active={active} isStreaming={isStreaming} large onJump={onJump} />
    </div>
  );
}

export default function TurnOutline({ isStreaming, panelOpen, container }: TurnOutlineProps) {
  // The user messages only, shallow-compared: they keep their identity while
  // an answer streams, so the outline is not re-rendered per token.
  const userMessages = useChatStore(useShallow(s => s.messages.filter(m => m.role === 'user')));
  // The questions before the loaded turns come first: listed, loaded on a jump.
  const olderTurns = useChatStore(s => s.olderTurns);
  const turns = useMemo(
    () => deriveTurns([...olderTurns.map(olderTurnMessage), ...userMessages]),
    [olderTurns, userMessages]);
  const labels = useMemo(() => turns.map(t => turnLabel(t.userMessage)), [turns]);
  const [ownOnly, toggleOwn] = useOwnOnly();
  const hasOthers = useMemo(() => turns.some(t => !isOwnTurn(t.userMessage)), [turns]);
  const groups = useMemo(() => groupTurns(turns, ownOnly && hasOthers), [turns, ownOnly, hasOthers]);
  const enabled = turns.length >= MIN_TURNS;
  const { active, jumpTo, atBottom } = useScrollSpy(container, turns, enabled);
  const fits = useGutterFits(container, enabled);
  if (!enabled) return null;

  const data: OutlineData = { turns, labels, groups, hasOthers, ownOnly: ownOnly && hasOthers, toggleOwn };
  return (
    <>
      <Floating data={data} active={active} isStreaming={isStreaming} panelOpen={panelOpen}
                fits={fits} onJump={jumpTo} />
      <MobileUI data={data} active={active} isStreaming={isStreaming} atBottom={atBottom} onJump={jumpTo} />
    </>
  );
}
