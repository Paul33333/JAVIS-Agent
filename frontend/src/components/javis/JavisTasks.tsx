/**
 * Javis's tasks, the parts every page shares: their states' words, icons and
 * colours, and `useJavisLive`, which keeps the tasks and the summary fresh
 * (mounted once by JavisNotifier in the app shell): on a `javis` live event
 * (the backend publishes one when a task starts, ends or is seen, and when a
 * watch / follow-up changes), on (re)connect, and every POLL_MS while a task
 * is live — a fallback when the live stream is down.
 */
import { useEffect } from 'react';
import { onLiveEvent } from '../../store/liveEvents';
import { useJavisStore, type JavisTask, type JavisTaskStatus } from '../../store/javisStore';
import { CircleCheckIcon, CircleSlashIcon, CircleXIcon, ClockIcon, LoaderIcon } from '../icons';

const POLL_MS = 30_000;

export const TASK_STATUS_LABEL: Record<JavisTaskStatus, string> = {
  queued: '排队中', running: '进行中', done: '已完成', failed: '失败', cancelled: '已停止',
};

export const isLive = (t: JavisTask) => t.status === 'queued' || t.status === 'running';

/** Keep the tasks (GET /javis/tasks: live, recently ended and unopened; the
    后台 page has them all) and the status summary fresh. Mount once. */
export function useJavisLive() {
  const mainlineId = useJavisStore(s => s.mainlineId);
  const anyLive = useJavisStore(s => s.tasks.some(isLive));
  useEffect(() => {
    if (!mainlineId) return;
    const refresh = () => {
      useJavisStore.getState().fetchTasks();
      useJavisStore.getState().fetchStatus();
    };
    refresh();
    return onLiveEvent(e => {
      if (e.type === 'javis' || e.type === 'hello' || e.type === 'resync') refresh();
    });
  }, [mainlineId]);
  useEffect(() => {
    if (!mainlineId || !anyLive) return;
    const t = setInterval(() => useJavisStore.getState().fetchTasks(), POLL_MS);
    return () => clearInterval(t);
  }, [mainlineId, anyLive]);
}

export function TaskStatusIcon({ status, className }: { status: JavisTaskStatus; className: string }) {
  if (status === 'running') return <LoaderIcon className={`${className} animate-spin text-accent`} />;
  if (status === 'queued') return <ClockIcon className={`${className} text-ink3`} />;
  if (status === 'done') return <CircleCheckIcon className={`${className} text-ok`} />;
  if (status === 'failed') return <CircleXIcon className={`${className} text-bad`} />;
  return <CircleSlashIcon className={`${className} text-ink3`} />;
}

/** The status word's colour. */
export function taskTone(status: JavisTaskStatus): string {
  return status === 'done' ? 'text-ok' : status === 'failed' ? 'text-bad' : status === 'running' ? 'text-accent' : 'text-ink3';
}
