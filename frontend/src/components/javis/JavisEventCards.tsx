/**
 * A Javis event message (the main line's "user" row of an event turn) as log
 * lines, one per event (utils/javisEvent): what happened and when. The message
 * itself is Javis's input — a schedule's brief, a task's report, a watch's
 * data — so it is folded: the owner reads Javis's own reply right below.
 */
import { useState } from 'react';
import { Link } from 'react-router-dom';
import type { EventBlock } from '../../utils/javisEvent';
import { clock } from '../../utils/day';
import MarkdownContent from '../markdown/MarkdownContent';
import JavisFileChips from './JavisFiles';
import {
  AlertTriangleIcon, BellIcon, ChevronRightIcon, CircleCheckIcon, CircleSlashIcon, CircleXIcon, ClockIcon, EyeIcon, HandIcon,
} from '../icons';

export function BlockIcon({ b, className = 'w-3.5 h-3.5' }: { b: EventBlock; className?: string }) {
  const cls = `${className} flex-shrink-0`;
  if (b.kind === 'task') {
    if (b.status === 'done') return <CircleCheckIcon className={`${cls} text-ok`} />;
    if (b.status === 'question') return <HandIcon className={`${cls} text-warn`} />;
    if (b.status === 'failed') return <CircleXIcon className={`${cls} text-bad`} />;
    return <CircleSlashIcon className={`${cls} text-ink3`} />;
  }
  if (b.kind === 'watch') return <EyeIcon className={`${cls} text-accent`} />;
  if (b.kind === 'watch_paused' || b.kind === 'system') return <AlertTriangleIcon className={`${cls} text-warn`} />;
  if (b.kind === 'reminder') return <BellIcon className={`${cls} text-ink3`} />;
  return <ClockIcon className={`${cls} text-ink3`} />;
}

/** "· 11-20 15:45" at the end of a head: the line's own clock says it. */
const HEAD_TIME = /\s*·\s*(?:\d{1,2}-\d{1,2}\s+)?\d{1,2}:\d{2}\s*$/;
/** Short enough to be the point itself (a reminder's note); longer is a brief. */
const INLINE_CHARS = 140;

function EventLine({ b, at }: { b: EventBlock; at?: number }) {
  const [open, setOpen] = useState(false);
  const inline = !!b.detail && (b.status === 'question' || (b.detail.length <= INLINE_CHARS && b.kind !== 'scheduled'));
  const hidden = [inline ? '' : b.detail, b.folded ?? ''].filter(Boolean).join('\n\n');
  const head = b.head.replace(HEAD_TIME, '');
  return (
    <div className="py-1">
      <div className="flex items-center gap-2 min-h-[28px] text-[13px]">
        <BlockIcon b={b} />
        {hidden ? (
          <button onClick={() => setOpen(o => !o)} aria-expanded={open} title={open ? '收起' : `展开${b.foldedLabel ?? '原文'}`}
                  className="group/ev min-w-0 flex items-center gap-1 text-ink2 hover:text-ink transition-colors">
            <span className="truncate font-medium">{head}</span>
            <ChevronRightIcon className={`w-3.5 h-3.5 flex-shrink-0 text-ink4 group-hover/ev:text-ink2 transition-transform ${open ? 'rotate-90' : ''}`} />
          </button>
        ) : <span className="min-w-0 truncate font-medium text-ink2">{head}</span>}
        {b.link && <Link to={b.link} className="flex-shrink-0 text-ink3 hover:text-ink underline decoration-line2 underline-offset-[3px]">打开任务</Link>}
        <span className="flex-1 h-px bg-line min-w-[16px]" aria-hidden="true" />
        {at != null && <span className="flex-shrink-0 text-xs text-ink3 num">{clock(at)}</span>}
      </div>
      {inline && <p className="pl-[22px] text-[13px] leading-relaxed text-ink2 whitespace-pre-wrap break-words">{b.detail}</p>}
      {b.files && b.link && (
        <JavisFileChips className="pl-[22px] mt-1.5"
          files={b.files.map(p => ({ conversation_id: b.link!.slice('/chat/'.length), path: p, name: p.slice(p.lastIndexOf('/') + 1) }))} />
      )}
      {open && hidden && (
        <div className="ml-[6px] mt-1.5 mb-2 pl-4 border-l border-line max-h-[420px] overflow-y-auto scrollbar-thin text-ink2 [&_.md-body]:text-[13px] [&_.md-body]:text-ink2">
          <MarkdownContent content={hidden} breaks />
        </div>
      )}
    </div>
  );
}

export default function JavisEventCards({ blocks, at }: { blocks: EventBlock[]; at?: number }) {
  return (
    <div data-testid="javis-event-cards">
      {blocks.map((b, i) => <EventLine key={i} b={b} at={i === 0 ? at : undefined} />)}
    </div>
  );
}
