/**
 * A settled turn's process, as one line: how many steps, how long, and the
 * steps themselves as a strip — one stroke each, as wide as it took, red where
 * one failed. Opens to the rows.
 */
import { memo, useMemo, type ReactNode } from 'react';
import type { Segment } from '../../types';
import { classifyCommand, TOOL_TYPE_CONFIG, toolLabelParts } from '../../utils/command';
import { formatDuration } from '../../utils/schedule';
import { ChevronRightIcon } from '../icons';

const MAX_STROKES = 80;

interface Stroke { key: number; width: number; failed: boolean; sub: boolean; title: string }

function strokesOf(segments: Segment[]): Stroke[] {
  const resp = new Map<number | undefined, Segment>();
  for (const s of segments) if (s.type === 'tool_resp' && !resp.has(s.toolIndex)) resp.set(s.toolIndex, s);
  const calls = segments.filter(s => s.type === 'tool_call');
  return calls.slice(0, MAX_STROKES).map((s, i) => {
    const r = resp.get(s.toolIndex);
    const sec = r ? Math.max(0, r.startTime - s.startTime) : 0;
    const cmd = s.command || s.content;
    const type = classifyCommand(cmd);
    return {
      key: i,
      // log: a ten-minute sub-agent must not turn the rest into hairlines.
      width: Math.round(3 + Math.min(22, Math.log2(1 + sec) * 3)),
      failed: r?.exitCode !== undefined && r.exitCode !== 0,
      sub: type === 'subagent',
      title: `${toolLabelParts(cmd, type, s.description).label || TOOL_TYPE_CONFIG[type].label}${sec >= 1 ? ` · ${formatDuration(sec)}` : ''}`,
    };
  });
}

function TurnProcess({ segments, seconds, open, onToggle, children }: {
  segments: Segment[];
  seconds?: number | null;
  open: boolean;
  onToggle: () => void;
  children: ReactNode;
}) {
  const strokes = useMemo(() => strokesOf(segments), [segments]);
  const steps = useMemo(() => segments.filter(s => s.type === 'tool_call').length, [segments]);
  const label = steps ? `${steps} 步` : '思考过程';
  return (
    <div className="mb-3" data-testid="turn-process">
      <button type="button" onClick={onToggle} aria-expanded={open} title={open ? '收起执行过程' : '展开执行过程'}
              className="group/proc max-w-full flex items-center gap-3 h-8 -ml-1 pl-1 pr-2 rounded-lg text-[13px] text-ink3 hover:text-ink hover:bg-wash transition-colors">
        <ChevronRightIcon className={`w-3.5 h-3.5 flex-shrink-0 transition-transform ${open ? 'rotate-90' : ''}`} />
        <span className="flex-shrink-0 num">{label}{seconds != null && seconds >= 1 ? ` · ${formatDuration(seconds)}` : ''}</span>
        {strokes.length > 0 && (
          <span className="flex items-center gap-[2px] min-w-0 overflow-hidden" aria-hidden="true">
            {strokes.map(s => (
              <span key={s.key} title={s.title} style={{ width: s.width }}
                    className={`h-[9px] rounded-[1.5px] flex-shrink-0 ${s.failed ? 'bg-bad/70' : s.sub ? 'bg-accent/60' : 'bg-line2 group-hover/proc:bg-ink4'}`} />
            ))}
          </span>
        )}
      </button>
      {open && <div className="mt-1 mb-4 ml-[6px] pl-4 border-l border-line [&_.md-body]:text-[14px] [&_.md-body]:text-ink2">{children}</div>}
    </div>
  );
}

export default memo(TurnProcess);
