/**
 * A turn's research plan as a record in its message: one collapsed line, which
 * opens to the steps. While the turn runs, RunPlanBar is where the plan is on
 * show: the page follows the bottom of the transcript, and this card is at the
 * top of the message.
 */
import { memo, useMemo, useState } from 'react';
import { ChevronRightIcon } from '../icons';
import PlanSteps, { PlanProgress } from './PlanSteps';
import { isEmptyPlan, parsePlan } from '../../utils/plan';

function PlanCard({ content, isStreaming }: { content: string; isStreaming: boolean }) {
  const plan = useMemo(() => parsePlan(content, isStreaming), [content, isStreaming]);

  const [open, setOpen] = useState(false);

  if (isEmptyPlan(content)) return null;

  return (
    <div>
      <button type="button" onClick={() => setOpen(o => !o)} aria-expanded={open}
              className="flex items-center gap-3 h-8 -ml-1 pl-1 pr-2 rounded-lg text-[13px] text-ink3 hover:text-ink hover:bg-wash transition-colors">
        <ChevronRightIcon className={`w-3.5 h-3.5 flex-shrink-0 transition-transform ${open ? 'rotate-90' : ''}`} />
        <span className="num">计划{plan.steps.length > 0 ? ` ${plan.resolved}/${plan.steps.length}` : ''}</span>
        {plan.steps.length > 0 && plan.resolved < plan.steps.length && <PlanProgress plan={plan} className="hidden sm:block w-24" />}
      </button>
      {open && (
        <div className="ml-[6px] pl-4 py-1 mb-3 border-l border-line">
          <PlanSteps plan={plan} content={content} />
        </div>
      )}
    </div>
  );
}

export default memo(PlanCard);
