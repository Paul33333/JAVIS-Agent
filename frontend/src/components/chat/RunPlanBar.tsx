/**
 * The running turn's research plan, one line above the composer: the page
 * follows the bottom of the transcript for minutes on end, so this is the one
 * place progress stays in sight. It opens upward over the transcript without
 * moving it, so looking at the plan does not stop the page following along.
 * Gone when the turn ends; PlanCard keeps the plan in the message.
 */
import { useEffect, useMemo, useRef, useState } from 'react';
import { useChatStore } from '../../store/chatStore';
import { ChevronRightIcon, ListChecksIcon } from '../icons';
import PlanSteps, { PlanProgress } from './PlanSteps';
import { isEmptyPlan, parsePlan } from '../../utils/plan';

export default function RunPlanBar() {
  const isStreaming = useChatStore(s => s.isStreaming);
  const conversationId = useChatStore(s => s.currentConversationId);
  // A string: the bar re-renders when the plan changes, not on every token.
  const content = useChatStore((s) => {
    const last = s.messages[s.messages.length - 1];
    return last?.role === 'assistant' ? last.segments.find(seg => seg.type === 'plan')?.content ?? '' : '';
  });
  const plan = useMemo(() => parsePlan(content, true), [content]);
  const [open, setOpen] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);
  const listRef = useRef<HTMLDivElement>(null);

  useEffect(() => { setOpen(false); }, [conversationId, isStreaming]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') setOpen(false); };
    const onDown = (e: MouseEvent) => {
      if (!rootRef.current?.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener('keydown', onKey);
    document.addEventListener('mousedown', onDown);
    return () => {
      document.removeEventListener('keydown', onKey);
      document.removeEventListener('mousedown', onDown);
    };
  }, [open]);

  // Keep the step in progress in view, by moving only this list.
  useEffect(() => {
    const list = listRef.current;
    const row = list?.querySelector<HTMLElement>('[data-plan-step="doing"]');
    if (!list || !row) return;
    const top = row.getBoundingClientRect().top - list.getBoundingClientRect().top + list.scrollTop;
    if (top < list.scrollTop || top + row.offsetHeight > list.scrollTop + list.clientHeight) {
      list.scrollTop = Math.max(0, top - list.clientHeight / 2);
    }
  }, [open, plan.doing]);

  if (!isStreaming || isEmptyPlan(content)) return null;

  const total = plan.steps.length;
  const status = total === 0 ? '点击查看'
    : plan.doing >= 0 ? `正在：${plan.steps[plan.doing].text}`
    : plan.resolved === total ? '步骤已全部完成' : '';

  return (
    <div ref={rootRef} className="relative mb-1.5">
      {open && (
        <div
          ref={listRef}
          id="run-plan-steps"
          className="absolute bottom-full inset-x-0 z-[35] mb-1.5 max-h-[45vh] overflow-y-auto scrollbar-thin px-4 py-3 rounded-xl shadow-lg
                     border border-line bg-raised/95 backdrop-blur-md animate-fade-in"
        >
          <PlanSteps plan={plan} content={content} />
        </div>
      )}
      <button
        type="button"
        onClick={() => setOpen(o => !o)}
        aria-expanded={open}
        aria-controls="run-plan-steps"
        className="w-full flex items-center gap-2 px-3 h-8 rounded-lg text-left text-[13px] text-ink2
                   hover:bg-wash transition-colors"
      >
        <ListChecksIcon className="flex-shrink-0 w-3.5 h-3.5 text-ink3" />
        <span className="flex-shrink-0 font-medium text-ink">计划</span>
        {total > 0 && (
          <>
            <span className="flex-shrink-0 num text-ink2">{plan.resolved}/{total}</span>
            <PlanProgress plan={plan} className="hidden sm:block flex-shrink-0 w-14" />
          </>
        )}
        <span className="flex-1 min-w-0 truncate text-ink2" aria-live="polite">{status}</span>
        <ChevronRightIcon className={`flex-shrink-0 w-3.5 h-3.5 text-ink3 transition-transform ${open ? 'rotate-90' : '-rotate-90'}`} />
      </button>
    </div>
  );
}
