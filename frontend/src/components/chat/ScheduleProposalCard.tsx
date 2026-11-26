/**
 * 定时任务草稿 — the agent proposed a scheduled task (`dra-schedule propose`).
 * A card per proposal under the answer; 检查并创建 opens the ordinary task
 * editor prefilled (connectors empty: the user picks them there), and only the
 * user's 保存 creates the task. A card whose task exists shows 已创建 instead
 * (the task remembers the card: origin_proposal_id), so it is not created twice.
 */
import { memo, useEffect, useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { useChatStore } from '../../store/chatStore';
import { useTaskStore } from '../../store/taskStore';
import type { ScheduleProposal, Segment } from '../../types';
import { browserTimezone, describeSchedule, formatFireTime, MODE_LABELS } from '../../utils/schedule';
import { skillGhostBtn, skillPrimaryBtn } from '../skills/skillStyles';
import { ArrowRightIcon, CalendarClockIcon, CheckIcon } from '../icons';

/** The proposals among a message's segments, in order. */
export function scheduleProposals(segments: Segment[]): ScheduleProposal[] {
  const out: ScheduleProposal[] = [];
  for (const s of segments) if (s.scheduleProposal) out.push(s.scheduleProposal);
  return out;
}

function Card({ proposal, conversationId }: { proposal: ScheduleProposal; conversationId: string }) {
  const created = useTaskStore(s => s.tasks.find(t => t.origin_proposal_id === proposal.id));
  const previewSchedule = useTaskStore(s => s.previewSchedule);
  const projectId = useChatStore(s => s.conversations.find(c => c.id === conversationId)?.project_id ?? null);
  const [runs, setRuns] = useState<string[] | null>(null);
  const [showPrompt, setShowPrompt] = useState(false);
  const [dismissed, setDismissed] = useState(false);
  const timezone = proposal.timezone || browserTimezone();

  useEffect(() => {
    if (created) return;
    let live = true;
    previewSchedule(proposal.schedule, timezone)
      .then(r => { if (live) setRuns(r); })
      .catch(() => { if (live) setRuns([]); });
    return () => { live = false; };
  }, [created, proposal.schedule, timezone, previewSchedule]);

  const open = () => useTaskStore.getState().openEditor({
    draft: {
      name: proposal.name, prompt: proposal.prompt, schedule: proposal.schedule, timezone,
      conversation_mode: proposal.conversation_mode, enabled: true,
      project_id: projectId, skills: [], connectors: [],
      origin_conversation_id: conversationId, origin_proposal_id: proposal.id,
    },
  });

  if (dismissed && !created) return null;
  return (
    <div className="rounded-2xl border border-line2 px-5 py-4">
      <div className="flex items-start gap-3">
        <CalendarClockIcon className="w-5 h-5 text-ink3 flex-shrink-0 mt-0.5" />
        <div className="flex-1 min-w-0">
          <p className="text-sm font-medium text-ink break-words">
            {created ? '定时任务' : '定时任务草稿'} · {proposal.name}
          </p>
          <p className="text-xs text-ink2">
            {describeSchedule(proposal.schedule)} · {MODE_LABELS[proposal.conversation_mode].title}
            {proposal.timezone && proposal.timezone !== browserTimezone() ? ` · ${proposal.timezone}` : ''}
          </p>
          {!created && runs && runs.length > 0 && (
            <p className="text-xs text-ink3 mt-0.5">
              接下来：{runs.map(formatFireTime).join('、')}
            </p>
          )}
          {!created && (
            <p className="text-xs text-ink2 mt-1">
              {proposal.conversation_mode === 'javis'
                ? 'Javis 只提议，任务要你确认后才会创建；到点后在主线里处理。'
                : 'Javis 只提议，任务要你确认后才会创建；需要用到的连接器在编辑器里选择。'}
            </p>
          )}
        </div>
        <div className="flex items-center gap-1 flex-shrink-0">
          {created ? (
            <Link to={`/tasks/${created.id}`} className={`${skillGhostBtn} inline-flex items-center gap-1`}>
              <CheckIcon className="w-3.5 h-3.5 text-ok" />已创建 · 查看任务<ArrowRightIcon className="w-3.5 h-3.5" />
            </Link>
          ) : (
            <>
              <button className={skillGhostBtn} onClick={() => setDismissed(true)}>忽略</button>
              <button className={skillPrimaryBtn} onClick={open}>检查并创建</button>
            </>
          )}
        </div>
      </div>
      <button onClick={() => setShowPrompt(v => !v)}
              className="mt-2 ml-8 text-xs text-accent hover:underline">
        {showPrompt ? '收起任务内容' : '查看任务内容'}
      </button>
      {showPrompt && (
        <pre className="mt-1.5 ml-8 max-h-60 overflow-auto whitespace-pre-wrap break-words rounded-lg bg-raised/70 border border-line px-3 py-2 text-xs text-ink2 font-sans">
          {proposal.prompt}
        </pre>
      )}
    </div>
  );
}

/** The proposal cards under an answer (nothing when the turn proposed none). */
function ScheduleProposalCards({ segments }: { segments: Segment[] }) {
  const conversationId = useChatStore(s => s.currentConversationId);
  const tasksLoaded = useTaskStore(s => s.tasksLoaded);
  const proposals = useMemo(() => scheduleProposals(segments), [segments]);
  const any = proposals.length > 0;
  // 已创建 is read from the task list (a card's task carries its id).
  useEffect(() => {
    if (any && !tasksLoaded) useTaskStore.getState().fetchTasks();
  }, [any, tasksLoaded]);
  if (!any || !conversationId) return null;
  return (
    <div className="mt-3 space-y-2">
      {proposals.map(p => <Card key={p.id} proposal={p} conversationId={conversationId} />)}
    </div>
  );
}

export default memo(ScheduleProposalCards);
