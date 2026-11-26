/**
 * Two kinds of activity-feed rows that are not the agent's own steps:
 *
 * - SteerNote: a message the user (or Javis, to its task) sent WHILE the turn ran, shown where it
 *   reached the agent (its next step). Right-aligned, like the user's own
 *   messages, but small — it is part of the process, not a new question.
 * - BgAgentNoticeRow: a background sub-agent finished and its result was
 *   handed to the agent (`dra-subagent … --background`). Opens its steps.
 */
import { memo } from 'react';
import type { BgAgentNotice } from '../../types';
import { useChatStore } from '../../store/chatStore';
import { fmtDuration } from './ToolCallBlock';
import { ChevronRightIcon } from '../icons';

export const SteerNote = memo(function SteerNote({ text, sender }: { text: string; sender?: 'typed' | 'event' }) {
  return (
    <div className="my-2" data-steer>
      <div className="w-fit max-w-full px-3.5 py-2 rounded-xl bg-wash">
        <div className="text-xs text-ink3 mb-0.5">
          {!sender ? '你在运行中补充' : sender === 'event' ? 'Javis 在运行中补充 · 事件触发' : 'Javis 在运行中补充'}
        </div>
        <div className="text-sm text-ink whitespace-pre-wrap break-words">{text}</div>
      </div>
    </div>
  );
});

const STATUS_LABEL: Record<string, string> = {
  done: '完成', failed: '失败', cancelled: '已取消', running: '运行中',
};

export const BgAgentNoticeRow = memo(function BgAgentNoticeRow({ content, messageId }: { content: string; messageId?: string }) {
  let n: BgAgentNotice | null = null;
  try { n = JSON.parse(content) as BgAgentNotice; } catch { /* malformed — render nothing */ }
  if (!n || !n.name) return null;
  const bad = n.status === 'failed';
  // Its steps are in the trace of the tool call that started (or continued)
  // it: clicking opens that call in the tool panel.
  const toolIndex = n.tool_index;
  const canOpen = !!messageId && toolIndex != null;
  const hint = n.work_dir ? `结果已交给 Javis · 完整结果：${n.work_dir}/result.md` : '结果已交给 Javis';
  return (
    <button
      type="button"
      disabled={!canOpen}
      onClick={() => { if (canOpen) useChatStore.getState().openToolDetail(messageId!, toolIndex!, 'user', { name: n!.name }); }}
      className={`group/row w-full flex items-center gap-2 h-7 px-1.5 mb-0.5 rounded-md text-left text-[13px] text-ink2 ${
        canOpen ? 'hover:bg-wash hover:text-ink' : 'cursor-default'
      }`}
      title={canOpen ? `${hint}\n点击查看它的执行过程` : hint}
      data-bg-notice
    >
      <span className={`w-3.5 h-3.5 flex items-center justify-center flex-shrink-0 ${bad ? 'text-bad' : 'text-ink3'}`}>◉</span>
      <span className="truncate min-w-0">
        后台子代理 <span className="font-medium text-ink">{n.name}</span>
        {n.runs > 1 ? `（第 ${n.runs} 次）` : ''} {STATUS_LABEL[n.status] || n.status}
      </span>
      <span className="ml-auto flex items-center gap-2 flex-shrink-0 text-xs num text-ink3">
        {n.tool_calls} 步 · {fmtDuration(n.elapsed)}
        {canOpen && (
          <ChevronRightIcon className="w-3.5 h-3.5 opacity-0 group-hover/row:opacity-100 transition-opacity" />
        )}
      </span>
    </button>
  );
});
