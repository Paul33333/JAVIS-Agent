/**
 * Under a tool row that started sub-agents: one quiet line per top-level
 * sub-agent — while it runs, its step count and what it is doing right now;
 * once it is over, its outcome. The steps themselves live in the tool panel;
 * each line opens it on THAT sub-agent. The feed stays one row per main-agent
 * step.
 */
import { memo } from 'react';
import { useChatStore } from '../../store/chatStore';
import { useToolTrace } from '../../hooks/useToolTrace';
import { STATUS_LABEL, isBadStatus, rowAgents } from '../../utils/subagentTrace';
import type { SubagentSummary } from '../../types';
import { TOOL_ICONS, LoaderIcon } from '../icons';
import { fmtDuration } from './ToolCallBlock';

const MAX_LINES = 3;

interface Props {
  messageId: string;
  index: number;
  traceId?: string;
  subagents?: SubagentSummary[];
}

function SubagentProgress({ messageId, index, traceId, subagents }: Props) {
  const { model } = useToolTrace(messageId, index, traceId);
  const rows = rowAgents(model, subagents);
  if (rows.length === 0) return null;
  const shown = rows.slice(0, MAX_LINES);
  const open = (agent?: string) =>
    useChatStore.getState().openToolDetail(messageId, index, 'user', agent ? { agent } : undefined);
  const lineClass = 'w-full flex items-center gap-1.5 min-w-0 h-5 rounded text-left hover:text-ink2 hover:bg-wash';

  return (
    <div
      className="w-full flex flex-col gap-0.5 pl-7 pr-1.5 -mt-0.5 mb-1 text-xs text-ink3"
      data-subagent-progress
    >
      {shown.map(r => {
        const running = r.status === 'running';
        const act = r.activity;
        const Icon = act?.toolType ? TOOL_ICONS[act.toolType] : null;
        const elapsed = r.elapsed ?? (r.endTs != null ? r.endTs - r.startTs : null);
        return (
          <button
            key={r.id}
            type="button"
            onClick={() => open(r.id)}
            title={`查看 ${r.name} 的执行过程`}
            className={lineClass}
            data-subagent-line={r.name}
          >
            {running ? (
              <LoaderIcon className="w-3 h-3 flex-shrink-0 text-accent animate-spin-slow" />
            ) : (
              <span className={`w-3 h-3 flex-shrink-0 flex items-center justify-center text-[10px] ${
                isBadStatus(r.status) ? 'text-bad' : r.status === 'done' ? 'text-ok' : 'text-warn'
              }`}>●</span>
            )}
            <span className="font-medium text-ink2 truncate max-w-[10rem] flex-shrink-0">{r.name}</span>
            {running ? (
              <>
                <span className="flex-shrink-0 num">· 第 {Math.max(1, r.toolCalls)} 步</span>
                {act && (
                  <span className="flex items-center gap-1 min-w-0">
                    <span className="flex-shrink-0">·</span>
                    {Icon && act.toolType && (
                      <Icon className={`w-3 h-3 flex-shrink-0 text-ink3`} />
                    )}
                    <span className="truncate">{act.label}</span>
                  </span>
                )}
              </>
            ) : (
              <span className="flex-shrink-0 num">
                · {STATUS_LABEL[r.status] ?? r.status} · {r.toolCalls} 步
                {elapsed != null && elapsed > 0 ? ` · ${fmtDuration(elapsed)}` : ''}
              </span>
            )}
          </button>
        );
      })}
      {rows.length > MAX_LINES && (
        <button type="button" onClick={() => open()} className={`${lineClass} pl-[18px]`}>
          还有 {rows.length - MAX_LINES} 个子代理…
        </button>
      )}
    </div>
  );
}

export default memo(SubagentProgress);
