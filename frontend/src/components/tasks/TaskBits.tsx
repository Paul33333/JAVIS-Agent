/** Small pieces shared by the scheduled-task list and detail pages. */
import { useCallback, useEffect, useState } from 'react';
import Switch from '../ui/Switch';
import { plainText } from '../../utils/plainText';
import { apiHeaders } from '../../store/chatStore';
import { formatTokens, parseTokenUsage } from '../../types';
import type { ScheduledTask, TaskRun, TaskRunStatus } from '../../types';
import { STATUS_META, TRIGGER_LABELS, formatDuration, formatFireTime } from '../../utils/schedule';
import {
  ArrowRightIcon, BellIcon, CircleCheckIcon, CircleSlashIcon, CircleXIcon, ClockIcon, LoaderIcon, StopIcon,
} from '../icons';

export function EnabledSwitch({ task, onToggle, busy }: {
  task: ScheduledTask; onToggle: (enabled: boolean) => void; busy?: boolean;
}) {
  return (
    <Switch checked={task.enabled} disabled={busy} onChange={onToggle}
            label={task.enabled ? '暂停任务' : '启用任务'} title={task.enabled ? '已启用 · 点击暂停' : '已暂停 · 点击启用'} />
  );
}

export function RunStatusIcon({ status, className = 'w-4 h-4' }: { status: TaskRunStatus; className?: string }) {
  const cls = `${className} ${STATUS_META[status].cls}`;
  switch (status) {
    case 'running': return <LoaderIcon className={`${cls} animate-spin-slow`} />;
    case 'succeeded': return <CircleCheckIcon className={cls} />;
    case 'failed': return <CircleXIcon className={cls} />;
    case 'missed': return <ClockIcon className={cls} />;
    default: return <CircleSlashIcon className={cls} />;
  }
}

/** Badges after a task's name: what state it is in, at a glance. */
export function TaskStateBadges({ task }: { task: ScheduledTask }) {
  const done = !task.enabled && task.schedule.type === 'once' && !!task.last_run_at && !task.disabled_reason;
  return (
    <>
      {task.created_by === 'agent' && (
        <span className="text-xs text-ink3" title="Javis 用 dra-later 给自己设的跟进；在后台的「跟进」里也能看到">Javis 设的跟进</span>
      )}
      {task.running && <span className="text-xs font-medium text-accent">运行中</span>}
      {done ? <span className="text-xs text-ink3">已执行</span> : !task.enabled && (
        <span className={`text-xs ${task.disabled_reason ? 'font-medium text-warn' : 'text-ink3'}`} title={task.disabled_reason || undefined}>
          {task.disabled_reason ? '已自动暂停' : '已暂停'}
        </span>
      )}
    </>
  );
}

/** "成功 · 3 分 12 秒 · 12.3K tokens" */
export function runStats(run: TaskRun): string {
  const parts: string[] = [STATUS_META[run.status].label];
  const dur = formatDuration(run.processing_time);
  if (dur) parts.push(`用时 ${dur}`);
  const tu = parseTokenUsage(run.token_usage);
  if (tu && tu.total_tokens > 0) parts.push(`${formatTokens(tu.total_tokens)} tokens`);
  return parts.join(' · ');
}

export async function cancelConversationRun(conversationId: string): Promise<void> {
  await fetch(`/api/runs/${conversationId}/cancel`, { method: 'POST', headers: apiHeaders() });
}

export function RunRow({ run, onOpen, onStopped }: {
  run: TaskRun; onOpen: (run: TaskRun) => void; onStopped?: () => void;
}) {
  const [stopping, setStopping] = useState(false);
  const fired = run.status !== 'missed' && run.status !== 'skipped';
  const when = fired ? run.started_at : (run.scheduled_for || run.started_at);
  const openable = !!run.conversation_id && fired;

  const stop = useCallback(async (e: React.MouseEvent) => {
    e.stopPropagation();
    if (!run.conversation_id) return;
    setStopping(true);
    try { await cancelConversationRun(run.conversation_id); } finally {
      setStopping(false);
      onStopped?.();
    }
  }, [run.conversation_id, onStopped]);

  return (
    <div
      onClick={() => openable && onOpen(run)}
      className={`group/run flex gap-3 py-3.5 ${openable ? 'cursor-pointer' : ''}`}
    >
      <RunStatusIcon status={run.status} className="w-4 h-4 mt-0.5 flex-shrink-0" />
      <div className="flex-1 min-w-0">
        <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
          <span className="text-sm font-medium text-ink num group-hover/run:underline decoration-line2 underline-offset-4">{formatFireTime(when)}</span>
          <span className="text-xs text-ink3">
            {TRIGGER_LABELS[run.trigger] || run.trigger}
          </span>
          {!run.read && <span className="w-1.5 h-1.5 rounded-full bg-accent" title="未读" />}
          <span className={`text-xs num ${STATUS_META[run.status].cls}`}>{runStats(run)}</span>
        </div>
        {run.status === 'running' ? (
          <div className="mt-1 text-xs text-ink2">正在后台运行 · 点击查看实时进度</div>
        ) : run.error ? (
          <div className="mt-1 text-xs text-bad line-clamp-2">{run.error}</div>
        ) : run.answer_preview ? (
          <div className="mt-1 text-[13px] text-ink2 line-clamp-2 leading-relaxed max-w-[76ch]">{plainText(run.answer_preview, 260)}</div>
        ) : null}
      </div>
      <div className="flex items-center gap-1 flex-shrink-0 self-center">
        {run.status === 'running' && run.conversation_id && (
          <button onClick={stop} disabled={stopping} title="停止本次运行"
                  className="flex items-center gap-1 px-2 py-1 rounded-lg text-xs text-ink2 hover:text-bad hover:bg-bad-wash transition-colors disabled:opacity-50">
            <StopIcon className="w-3 h-3" />停止
          </button>
        )}
        {openable && (
          <ArrowRightIcon className="w-4 h-4 text-ink4 group-hover/run:text-ink transition-colors" />
        )}
      </div>
    </div>
  );
}

/** Browser-notification opt-in. Notifications are a bonus on top of the
    in-app inbox, so a browser without the API just doesn't show the button. */
export function NotificationToggle() {
  const supported = typeof window !== 'undefined' && 'Notification' in window;
  const [perm, setPerm] = useState<NotificationPermission>(supported ? Notification.permission : 'denied');
  useEffect(() => {
    if (!supported) return;
    const t = setInterval(() => setPerm(Notification.permission), 5000);
    return () => clearInterval(t);
  }, [supported]);
  if (!supported) return null;
  if (perm === 'granted') {
    return (
      <span className="hidden sm:inline-flex items-center gap-1 text-xs text-ink3" title="任务完成时会弹出系统通知">
        <BellIcon className="w-3.5 h-3.5" />桌面通知已开启
      </span>
    );
  }
  if (perm === 'denied') {
    return (
      <span className="hidden sm:inline-flex items-center gap-1 text-xs text-ink3"
            title="浏览器已阻止本站通知，可在地址栏的站点设置中重新允许">
        <BellIcon className="w-3.5 h-3.5" />通知已被阻止
      </span>
    );
  }
  return (
    <button
      onClick={async () => setPerm(await Notification.requestPermission())}
      className="btn-quiet"
      title="任务完成时弹出系统通知（即使切换到了其他标签页）"
    >
      <BellIcon className="w-3.5 h-3.5" />开启桌面通知
    </button>
  );
}
