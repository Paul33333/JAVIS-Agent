import { useEffect, useState } from 'react';
import { useChatStore } from '../../store/chatStore';
import { useJavisStore } from '../../store/javisStore';
import { useLiveStore } from '../../store/liveEvents';

/**
 * The Javis mark (docs/architecture/design.md): a lowercase j that is also a
 * sun over a horizon. The stroke is the horizon's bowl, in the text colour;
 * the dot is the sun, and Javis's status light. Its state is real:
 *
 * - idle      the dot, at rest                 — online, nothing running
 * - working   a light runs along the bowl      — the main line or a task runs
 * - alert     an amber dot, pulsing            — Javis or a task waits on the owner, or an unread notice
 * - offline   a hollow dot, the bowl faded     — the live stream has been down a while
 *
 * Beside the state, `ready` puts a green dot in the bowl: a task's result the
 * owner has not opened. It is a second light, not a fifth state, because a
 * result often waits while other work goes on (javis.md §P3.32).
 *
 * Motion is CSS (index.css .mark-*) and stops for prefers-reduced-motion.
 */

export type JavisState = 'idle' | 'working' | 'alert' | 'offline';

/** Priority: offline > alert > working > idle. */
export function deriveJavisState(s: {
  online: boolean; unread: number; waiting: number; mainlineRunning: boolean; tasksRunning: number;
}): JavisState {
  if (!s.online) return 'offline';
  // Waiting is read from the live turns: a notice read is not a question answered.
  if (s.waiting > 0 || s.unread > 0) return 'alert';
  if (s.mainlineRunning || s.tasksRunning > 0) return 'working';
  return 'idle';
}

/** Javis's state for the owner; null for anyone else (no main line). The
    live stream counts as down only after OFFLINE_AFTER_MS, so a page load or
    a quick reconnect never flashes grey. */
const OFFLINE_AFTER_MS = 8000;
export function useJavisState(): JavisState | null {
  const mainlineId = useJavisStore(s => s.mainlineId);
  const unread = useJavisStore(s => s.unread.length);
  const waiting = useJavisStore(s => s.summary?.waiting?.length ?? 0);
  const tasksRunning = useJavisStore(s => s.summary?.tasks_running ?? 0);
  const mainlineRunning = useChatStore(s => !!mainlineId && !!s.conversations.find(c => c.id === mainlineId)?.running);
  const live = useLiveStore(s => s.live);
  const [online, setOnline] = useState(true);
  useEffect(() => {
    if (live) { setOnline(true); return; }
    const t = setTimeout(() => setOnline(false), OFFLINE_AFTER_MS);
    return () => clearTimeout(t);
  }, [live]);
  if (!mainlineId) return null;
  return deriveJavisState({ online, unread, waiting, mainlineRunning, tasksRunning });
}

/** How many task results wait unopened (`ready` when > 0). */
export function useJavisReady(): number {
  return useJavisStore(s => (s.mainlineId ? s.summary?.tasks_unseen ?? 0 : 0));
}

export const STATE_LABEL: Record<JavisState, string> = {
  idle: '待命', working: '工作中', alert: '有事找你', offline: '离线',
};

const BOWL = 'M88 54V70A30 30 0 0 1 28 70';
const SUN = { x: 88, y: 24, r: 13 };
const IN_BOWL = { x: 58, y: 64, r: 11 };

export default function JavisMark({ size = 28, state = 'idle', ready = false, animated = true, className = '', title }: {
  size?: number;
  state?: JavisState;
  /** A task result waits unopened: a green dot in the bowl. */
  ready?: boolean;
  /** Motion (the running light, the amber pulse). */
  animated?: boolean;
  className?: string;
  title?: string;
}) {
  const off = state === 'offline';
  const sun = state === 'alert' ? 'rgb(var(--c-warn))' : 'rgb(var(--c-accent))';
  return (
    <svg width={size} height={size} viewBox="0 0 120 120" fill="none" className={`flex-shrink-0 ${className}`}
         role={title ? 'img' : undefined} aria-label={title} aria-hidden={title ? undefined : true}>
      {title && <title>{title}</title>}
      <path d={BOWL} stroke="currentColor" strokeWidth="17" strokeLinecap="round" opacity={off ? 0.35 : 1} />
      {state === 'working' && animated && (
        <path d={BOWL} className="mark-run" pathLength={100} stroke={sun} strokeWidth="17" strokeLinecap="round" />
      )}
      {off
        ? <circle cx={SUN.x} cy={SUN.y} r={SUN.r - 3} stroke="currentColor" strokeWidth="6" opacity="0.5" />
        : <circle cx={SUN.x} cy={SUN.y} r={SUN.r} fill={sun} className={state === 'alert' && animated ? 'mark-pulse' : ''} />}
      {ready && !off && <circle data-ready="" cx={IN_BOWL.x} cy={IN_BOWL.y} r={IN_BOWL.r} fill="rgb(var(--c-ok))" />}
    </svg>
  );
}

/** The favicon for a state, as an SVG data URL: on its own dark tile, so it
    reads on a light and a dark tab bar alike. */
export function faviconSvg(state: JavisState, ready = false): string {
  const sun = state === 'alert' ? '#f0b04c' : state === 'offline' ? '#6b7078' : '#7fb2f7';
  const svg = `<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 120 120'>`
    + `<rect width='120' height='120' rx='28' fill='#17181b'/>`
    + `<g transform='translate(60 60) scale(.74) translate(-58 -60)'>`
    + `<path d='${BOWL}' stroke='${state === 'offline' ? '#6b7078' : '#f4f4f2'}' stroke-width='18' stroke-linecap='round' fill='none'/>`
    + `<circle cx='${SUN.x}' cy='${SUN.y - 2}' r='16' fill='${sun}'/>`
    + (ready && state !== 'offline' ? `<circle data-ready='' cx='${IN_BOWL.x}' cy='${IN_BOWL.y - 2}' r='14' fill='#62c294'/>` : '')
    + `</g></svg>`;
  return 'data:image/svg+xml,' + svg.replace(/</g, '%3C').replace(/>/g, '%3E').replace(/#/g, '%23');
}
