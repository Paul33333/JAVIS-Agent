/**
 * The home page's head (docs/architecture/design.md): today, midnight to
 * midnight, as a strip of sky. The past has its colour; the hours to come
 * have none yet, and take it on as the day passes. On it: the sun or the moon
 * where it stands now, and a mark for everything Javis did or will do today —
 * each one a link. The two ends are night in every season, so the greeting
 * sits on the left in white.
 */
import { useMemo, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { useChatStore } from '../../store/chatStore';
import { useDeskStore } from '../../store/deskStore';
import { useJavisStore } from '../../store/javisStore';
import { useTaskStore } from '../../store/taskStore';
import { useNow } from '../../hooks/useNow';
import { clock, dayMarks, longDate, startOfDay, type DayMark } from '../../utils/day';
import { bodyAt, greeting, hourOf, sunTimes } from '../../utils/sky';
import { selectModelMissing, statusLine } from '../../utils/javisStatus';
import { useJavisState } from '../javis/JavisMark';
import SkyCanvas from './SkyCanvas';

const DAY = 86_400_000;
const pct = (at: number, from: number) => ((at - from) / DAY) * 100;
/** From here right, the sun or moon stands low: the controls are above it. */
const CONTROLS_PCT = 82;
const UNDER_CONTROLS_TOP = 70;
/** Marks closer than this share a column. */
const STACK_PCT = 0.9;

// Seeded, so the stars keep their places: [x%, y%, size].
const STARS = Array.from({ length: 46 }, (_, i) => {
  const r = (n: number) => { const v = Math.sin((i + 1) * n) * 43758.5453; return v - Math.floor(v); };
  const x = r(12.9898);
  return [x < 0.55 ? (x / 0.55) * 23 : 79 + ((x - 0.55) / 0.45) * 21, 6 + r(78.233) * 60, r(37.719) > 0.75 ? 1.6 : 1] as const;
});

const MARK_CLS: Record<DayMark['state'], string> = {
  done: 'bg-white',
  failed: 'bg-[#ff9c94]',
  running: 'bg-[#8fc2ff] animate-pulse-dot',
  next: 'border-[1.5px] border-white/90',
  notice: 'bg-[#ffd27a]',
};

const STATE_WORD: Record<DayMark['state'], string> = {
  done: '已完成', failed: '没做成', running: '进行中', next: '将要', notice: '通知',
};

export function useDayMarks(now: number): DayMark[] {
  const scheduled = useTaskStore(s => s.tasks);
  const tasks = useJavisStore(s => s.tasks);
  const mainlineId = useJavisStore(s => s.mainlineId);
  const followups = useDeskStore(s => s.followups);
  const notices = useDeskStore(s => s.notices);
  return useMemo(() => dayMarks({ scheduled, tasks, followups, notices, mainlineId }, now),
                 [scheduled, tasks, followups, notices, mainlineId, now]);
}

/** Who is busy, in one sentence, and where it leads. */
export function useStatusSentence() {
  const summary = useJavisStore(s => s.summary);
  const unread = useJavisStore(s => s.unread.length);
  const mainlineId = useJavisStore(s => s.mainlineId);
  const mainlineRunning = useChatStore(s => !!mainlineId && !!s.conversations.find(c => c.id === mainlineId)?.running);
  const modelMissing = useChatStore(selectModelMissing);
  const state = useJavisState() ?? 'idle';
  const busy = (summary?.tasks_running ?? 0) + (summary?.tasks_queued ?? 0);
  const asks = summary?.waiting ?? [];
  // One task waits: straight to it. (The main line's own question is on this page.)
  const to = asks.length === 1 && asks[0].task_id ? `/chat/${asks[0].conversation_id}`
    : busy && !summary?.tasks_unseen ? '/javis?tab=tasks&status=live' : '/javis?tab=tasks';
  return { state, to, sentence: statusLine({ summary, offline: state === 'offline', unread, mainlineRunning, modelMissing }) };
}

export default function DayBand({ actions }: { actions?: React.ReactNode }) {
  const now = useNow(20_000);
  const navigate = useNavigate();
  const userName = useChatStore(s => s.userName);
  const marks = useDayMarks(now);
  const { state, to, sentence } = useStatusSentence();
  const [hover, setHover] = useState<string | null>(null);

  const date = new Date(now);
  const from = startOfDay(now);
  const sun = sunTimes(date);
  const hour = hourOf(date);
  const at = (hour / 24) * 100;
  const body = bodyAt(hour, sun);

  // Marks that would overlap stand on each other.
  const placed = useMemo(() => {
    let lastX = -9, level = 0;
    return marks.map(m => {
      const x = pct(m.at, from);
      if (x - lastX < STACK_PCT) level += 1; else { level = 0; lastX = x; }
      return { m, x, level: Math.min(level, 3) };
    });
  }, [marks, from]);
  const hovered = placed.find(p => p.m.id === hover);

  return (
    <header className="relative flex-shrink-0 z-10" data-testid="javis-status-bar">
      <div className="relative h-[92px] md:h-[104px] overflow-hidden isolate">
        <SkyCanvas date={date} className="absolute inset-0" />
        {/* The hours to come: their colour is not there yet. */}
        <div className="absolute inset-y-0 right-0 backdrop-grayscale backdrop-brightness-[.62]" style={{ left: `${at}%` }} aria-hidden="true" />
        {STARS.map(([x, y, s], i) => (
          <span key={i} aria-hidden="true" className="absolute rounded-full bg-white/60" style={{ left: `${x}%`, top: `${y}%`, width: s, height: s }} />
        ))}
        {/* Keeps the greeting legible where it outgrows the night. */}
        <div className="absolute inset-y-0 left-0 w-[72%] md:w-[38%] bg-gradient-to-r from-[#0a1020]/85 via-[#0a1020]/50 to-transparent" aria-hidden="true" />
        {/* Now. */}
        <div className="absolute inset-y-0 w-px bg-white/50" style={{ left: `${at}%` }} aria-hidden="true" />
        <div aria-hidden="true" className="absolute -translate-x-1/2 -translate-y-1/2 hidden md:block"
             style={{ left: `${at}%`, top: `${at > CONTROLS_PCT ? UNDER_CONTROLS_TOP : 74 - body.y * 46}%` }}>
          {body.body === 'sun'
            ? <span className="block w-5 h-5 md:w-6 md:h-6 rounded-full bg-[#fff6df] shadow-[0_0_24px_8px_rgba(255,236,190,.55)]" />
            : <span className="block w-4 h-4 md:w-5 md:h-5 rounded-full bg-[#eef1f8] shadow-[0_0_18px_4px_rgba(220,230,255,.35)]" />}
        </div>
      </div>

      {/* Greeting: on the night that begins the day. */}
      <div className="absolute inset-x-0 top-0 h-[92px] md:h-[104px] flex flex-col justify-start pt-3.5 md:pt-0 md:justify-center pl-4 md:pl-8 pointer-events-none text-white">
        <div className="pointer-events-auto w-fit max-w-[56%] md:max-w-[min(46%,380px)] [text-shadow:0_1px_10px_rgb(8_14_30/.55)]">
          <div className="hidden md:flex items-baseline gap-2 text-xs text-white/75 num">
            <span>{longDate(now)}</span><span>{clock(now)}</span>
          </div>
          <h1 className="text-lg md:text-[22px] font-semibold tracking-tight leading-tight md:mt-0.5">
            {userName ? `${greeting(hour)}，${userName}` : greeting(hour)}
          </h1>
          <Link to={to} title={sentence}
                className={`mt-0.5 md:mt-1 line-clamp-1 md:line-clamp-2 text-xs md:text-[13px] hover:underline underline-offset-2 ${
                  state === 'alert' ? 'text-[#ffd27a] font-medium' : 'text-white/80'}`}>
            {sentence}
          </Link>
        </div>
      </div>
      {actions && <div className="absolute right-3 md:right-5 top-2.5 md:top-3 flex items-center gap-1 text-white">{actions}</div>}

      {/* Marks stand on the horizon. */}
      <div className="absolute inset-x-0 top-0 h-[92px] md:h-[104px] pointer-events-none">
        {placed.map(({ m, x, level }) => (
          <button key={m.id} type="button" onClick={() => navigate(m.to)}
                  onMouseEnter={() => setHover(m.id)} onMouseLeave={() => setHover(h => (h === m.id ? null : h))}
                  onFocus={() => setHover(m.id)} onBlur={() => setHover(null)}
                  aria-label={`${clock(m.at)} ${STATE_WORD[m.state]}：${m.label}`}
                  className="absolute pointer-events-auto w-4 h-4 -ml-2 flex items-center justify-center"
                  style={{ left: `${x}%`, bottom: 8 + level * 11 }}>
            <span className={`block w-[7px] h-[7px] rounded-full shadow-[0_0_0_2px_rgb(10_16_32/.45)] transition-transform ${MARK_CLS[m.state]} ${hover === m.id ? 'scale-150' : ''}`} />
          </button>
        ))}
      </div>
      {hovered && (
        <div className="absolute z-20 top-full mt-1.5 pop px-3 py-2 max-w-[300px] pointer-events-none animate-fade-in"
             style={hovered.x > 70 ? { right: `${Math.max(1, 100 - hovered.x - 3)}%` } : { left: `${Math.max(1, hovered.x - 3)}%` }}>
          <div className="text-xs text-ink3 num">{clock(hovered.m.at)} · {STATE_WORD[hovered.m.state]}</div>
          <div className="text-[13px] text-ink leading-snug line-clamp-2">{hovered.m.label}</div>
        </div>
      )}
    </header>
  );
}
