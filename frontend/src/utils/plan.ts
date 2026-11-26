/**
 * The research plan: the agent's TODO.md, as steps. `- [x]` done, `- [-]`
 * skipped, `- [~]` being worked on, `- [ ]` not started.
 */

export type PlanStepStatus = 'done' | 'skipped' | 'doing' | 'pending';

export interface PlanStep {
  text: string;
  status: PlanStepStatus;
}

export interface Plan {
  steps: PlanStep[];
  /** Steps that need no more work: done or skipped. */
  resolved: number;
  /** Index of the step in progress, or -1. */
  doing: number;
}

const CHECKBOX_RE = /^\s*(?:[-*+]|\d+[.)])\s*\[([ xX~-])\]\s+(.+)$/;

/**
 * `running`: whether a step can be in progress at all. One the agent marked
 * `[~]` is it; otherwise it is the first not started, which is a guess: the
 * agent may tick several at once, or work on a later one.
 */
export function parsePlan(content: string, running: boolean): Plan {
  const parsed: { text: string; mark: string }[] = [];
  for (const line of content.split('\n')) {
    const m = line.match(CHECKBOX_RE);
    if (m) parsed.push({ text: m[2].trim(), mark: m[1].toLowerCase() });
  }
  let doing = -1;
  if (running) {
    doing = parsed.findIndex(s => s.mark === '~');
    if (doing < 0) doing = parsed.findIndex(s => s.mark === ' ');
  }
  const steps = parsed.map(({ text, mark }, i): PlanStep => ({
    text,
    status: i === doing ? 'doing' : mark === 'x' ? 'done' : mark === '-' ? 'skipped' : 'pending',
  }));
  return { steps, doing, resolved: steps.filter(s => s.status === 'done' || s.status === 'skipped').length };
}

/**
 * Nothing worth showing. The workspace init script seeds TODO.md with a
 * "# Task Journal" template; the backend baselines it away before emitting plan
 * updates, but plan segments persisted before that fix would still show it.
 */
export function isEmptyPlan(content: string): boolean {
  if (!content.trim()) return true;
  return content.trimStart().startsWith('# Task Journal') && parsePlan(content, false).steps.length === 0;
}
