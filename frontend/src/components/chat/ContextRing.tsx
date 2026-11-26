/**
 * How full the main agent's context is, while a turn runs: a small ring and
 * percentage beside the model badge, with the numbers on hover. Compaction is
 * automatic, so there is nothing to do about it: it only explains a slower turn
 * or a compaction. Hidden below `sm`: no room in the composer's row, no hover.
 */
import { useChatStore } from '../../store/chatStore';
import { contextPercent, formatPercent, formatTokens, nearCompaction } from '../../utils/contextUsage';

const SIZE = 16;
const RADIUS = 6.5;
const CIRCUMFERENCE = 2 * Math.PI * RADIUS;

export default function ContextRing() {
  const usage = useChatStore(s => s.contextUsage);
  if (!usage) return null;

  const percent = contextPercent(usage);
  const shown = formatPercent(percent);
  const compactAt = usage.window > 0 ? Math.round((usage.threshold / usage.window) * 100) : 0;
  const near = nearCompaction(usage);
  const numbers = `${formatTokens(usage.tokens)} / ${formatTokens(usage.window)}`;
  const compaction = usage.compactions > 0
    ? `接近 ${compactAt}% 时自动压缩 · 本轮已压缩 ${usage.compactions} 次`
    : `接近 ${compactAt}% 时自动压缩`;

  return (
    <span
      tabIndex={0}
      role="img"
      aria-label={`上下文占用 ${shown}，${numbers}，${compaction}`}
      className="group relative flex-shrink-0 hidden sm:flex items-center gap-1 h-6 px-1 rounded-md outline-none
                 text-xs num text-ink3
                 hover:bg-wash focus-visible:ring-2 focus-visible:ring-accent/25"
    >
      <svg width={SIZE} height={SIZE} viewBox={`0 0 ${SIZE} ${SIZE}`} className="-rotate-90" aria-hidden="true">
        <circle cx={SIZE / 2} cy={SIZE / 2} r={RADIUS} fill="none" strokeWidth="2"
                className="stroke-line2" />
        <circle cx={SIZE / 2} cy={SIZE / 2} r={RADIUS} fill="none" strokeWidth="2" strokeLinecap="round"
                strokeDasharray={CIRCUMFERENCE}
                strokeDashoffset={CIRCUMFERENCE * (1 - percent / 100)}
                className={`transition-all duration-500 ${near ? 'stroke-warn' : 'stroke-accent'}`} />
      </svg>
      {/* Without the number the arc reads as a loading spinner. */}
      <span aria-hidden="true">{shown}</span>
      <span
        className="pointer-events-none absolute bottom-full left-1/2 -translate-x-1/2 z-40 mb-2 hidden group-hover:block group-focus:block
                   w-max max-w-[260px] px-3 py-2 rounded-lg shadow-lg text-left text-xs leading-relaxed
                   pop text-ink"
      >
        <span className="block font-semibold">上下文 {shown}（{numbers}）</span>
        <span className="block text-ink2">{compaction}</span>
        <span className="block text-ink3">子代理有各自的上下文，不计入</span>
      </span>
    </span>
  );
}
