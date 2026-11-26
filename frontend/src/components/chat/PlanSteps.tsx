/** A plan's body, in the message's card and in the bar above the composer. */
import { CheckIcon, LoaderIcon } from '../icons';
import MarkdownContent from '../markdown/MarkdownContent';
import type { Plan, PlanStepStatus } from '../../utils/plan';

function StepIcon({ status }: { status: PlanStepStatus }) {
  if (status === 'done') {
    return (
      <span className="flex items-center justify-center w-4 h-4 text-ok">
        <CheckIcon className="w-3 h-3" />
      </span>
    );
  }
  if (status === 'doing') return <LoaderIcon className="w-3.5 h-3.5 text-accent animate-spin-slow" />;
  if (status === 'skipped') {
    return <span className="w-3.5 h-3.5 rounded-full border-[1.5px] border-dashed border-line2" />;
  }
  return <span className="w-3.5 h-3.5 rounded-full border-[1.5px] border-line2" />;
}

const TEXT_STYLE: Record<PlanStepStatus, string> = {
  done: 'text-ink3',
  skipped: 'text-ink3 line-through',
  doing: 'text-ink font-medium',
  pending: 'text-ink2',
};

export default function PlanSteps({ plan, content }: { plan: Plan; content: string }) {
  if (plan.steps.length === 0) {
    // TODO.md without checkboxes: show what the agent wrote rather than hiding it.
    return <div className="text-[13px] leading-relaxed"><MarkdownContent content={content} /></div>;
  }
  return (
    <ul className="space-y-1.5">
      {plan.steps.map((step, i) => (
        <li key={i} data-plan-step={step.status} className="flex items-start gap-2.5 text-[13px] leading-relaxed">
          <span className="flex-shrink-0 mt-0.5 flex items-center justify-center w-4 h-4">
            <StepIcon status={step.status} />
          </span>
          <span className={`min-w-0 break-words ${TEXT_STYLE[step.status]}`}>{step.text}</span>
        </li>
      ))}
    </ul>
  );
}

export function PlanProgress({ plan, className = '' }: { plan: Plan; className?: string }) {
  return (
    <span className={`block h-1 rounded-full bg-line overflow-hidden ${className}`}>
      <span
        className="block h-full rounded-full bg-ink3 transition-all duration-500"
        style={{ width: `${(plan.resolved / plan.steps.length) * 100}%` }}
      />
    </span>
  );
}
