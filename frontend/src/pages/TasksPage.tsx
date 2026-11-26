/**
 * 定时任务 (/tasks): the scheduled tasks as a timetable — the time first, then
 * what, then how the last one went. In the order they come up. Editing happens
 * in TaskEditor.
 */
import { useCallback, useEffect, useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import PageHeader, { Page } from '../components/shell/PageHeader';
import { useNow } from '../hooks/useNow';
import { clock, dayLabel } from '../utils/day';
import { plainText } from '../utils/plainText';
import { useTaskStore } from '../store/taskStore';
import type { ScheduledTask } from '../types';
import {
  TASK_TEMPLATES, browserTimezone, describeSchedule, emptyDraft, formatFireTime, formatRelative,
} from '../utils/schedule';
import { EnabledSwitch, NotificationToggle, RunStatusIcon, TaskStateBadges, runStats } from '../components/tasks/TaskBits';
import { AlertTriangleIcon, LoaderIcon, PlayIcon, PlusIcon } from '../components/icons';

export function TemplateGrid() {
  const openEditor = useTaskStore(s => s.openEditor);
  return (
    <ul className="divide-y divide-line border-y border-line">
      {TASK_TEMPLATES.map(t => (
        <li key={t.title}>
          <button onClick={() => openEditor({ draft: { ...t.draft, timezone: browserTimezone(), enabled: true } })}
                  className="group w-full flex items-baseline gap-5 py-3.5 text-left">
            <span className="w-32 flex-shrink-0 text-[13px] text-ink3 num">{describeSchedule(t.draft.schedule)}</span>
            <span className="flex-1 min-w-0">
              <span className="block text-[15px] font-medium text-ink group-hover:underline decoration-line2 underline-offset-4">{t.title}</span>
              <span className="block mt-0.5 text-[13px] text-ink2">{t.blurb}</span>
            </span>
          </button>
        </li>
      ))}
    </ul>
  );
}

/** The time of day a schedule names, or a short word when it has none. */
function clockOf(t: ScheduledTask): string {
  const spec = t.schedule;
  if ('time' in spec) return spec.time;
  if (spec.type === 'once') return spec.run_at.slice(11, 16);
  return t.next_run_at ? clock(Date.parse(t.next_run_at)) : '—';
}

/** One line of the timetable: when, what, how the last one went. */
function TaskLine({ task, now }: { task: ScheduledTask; now: number }) {
  const navigate = useNavigate();
  const updateTask = useTaskStore(s => s.updateTask);
  const runTask = useTaskStore(s => s.runTask);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const act = useCallback(async (fn: () => Promise<unknown>) => {
    setBusy(true);
    setError(null);
    try { await fn(); } catch (err) {
      setError(err instanceof Error ? err.message : '操作失败');
      setTimeout(() => setError(null), 4000);
    } finally { setBusy(false); }
  }, []);

  const last = task.last_run;
  const activeConv = task.active_run?.conversation_id;
  const next = task.enabled && task.next_run_at ? Date.parse(task.next_run_at) : null;

  return (
    <li onClick={() => navigate(`/tasks/${task.id}`)} data-testid="scheduled-row"
        className="group cursor-pointer flex gap-5 md:gap-8 py-5">
      <div className="w-[68px] md:w-[86px] flex-shrink-0">
        <div className={`text-[22px] md:text-[26px] leading-none font-medium tracking-tight num ${task.enabled ? 'text-ink' : 'text-ink3'}`}>{clockOf(task)}</div>
        <div className="mt-1.5 text-xs text-ink3 truncate">{describeSchedule(task.schedule).replace(/\s*·?\s*\d{1,2}:\d{2}$/, '')}</div>
      </div>
      <div className={`flex-1 min-w-0 ${task.enabled ? '' : 'opacity-60'}`}>
        <div className="flex flex-wrap items-baseline gap-x-2.5 gap-y-0.5">
          <h3 className="text-[15px] font-medium text-ink group-hover:underline decoration-line2 underline-offset-4">{task.name}</h3>
          <TaskStateBadges task={task} />
          {last && !last.read && <span className="text-xs font-medium text-ok">新结果</span>}
        </div>
        <p className="mt-1 text-[13px] text-ink2 line-clamp-1 leading-relaxed">{plainText(task.prompt, 200)}</p>
        <div className="mt-1.5 flex flex-wrap items-center gap-x-2 text-xs text-ink3 num">
          {error ? <span className="text-bad">{error}</span> : task.disabled_reason ? (
            <span className="flex items-center gap-1 text-warn"><AlertTriangleIcon className="w-3.5 h-3.5 flex-shrink-0" />{task.disabled_reason}</span>
          ) : (
            <>
              {next != null && <span>{next < now ? '该运行了' : <>下次 {dayLabel(next, now)}（{formatRelative(task.next_run_at, now)}）</>}</span>}
              {last && (
                <span className="inline-flex items-center gap-1" title={runStats(last)}>
                  <RunStatusIcon status={last.status} className="w-3.5 h-3.5" />上次 {formatFireTime(last.started_at)}
                </span>
              )}
              {!last && next == null && <span>尚未运行</span>}
            </>
          )}
        </div>
      </div>
      <div className="flex items-start gap-3 flex-shrink-0" onClick={e => e.stopPropagation()}>
        {task.running ? (
          <button onClick={() => { if (activeConv) navigate(`/chat/${activeConv}`); }} disabled={!activeConv} className="btn-quiet btn-sm text-accent hover:text-accent">
            <LoaderIcon className="w-3.5 h-3.5 animate-spin-slow" />查看进度
          </button>
        ) : (
          <button onClick={() => act(async () => { const res = await runTask(task.id); navigate(`/chat/${res.conversation_id}`); })}
                  disabled={busy} title="不等计划时间，立即运行一次"
                  className="btn-quiet btn-sm hidden sm:inline-flex md:opacity-0 md:group-hover:opacity-100 focus:opacity-100 transition-opacity">
            {busy ? <LoaderIcon className="w-3.5 h-3.5 animate-spin-slow" /> : <PlayIcon className="w-3.5 h-3.5" />}
            <span className="hidden sm:inline">立即运行</span>
          </button>
        )}
        <span className="pt-1"><EnabledSwitch task={task} busy={busy} onToggle={en => act(() => updateTask(task.id, { enabled: en }))} /></span>
      </div>
    </li>
  );
}

/** Running first, then by what comes next; paused and finished ones last. */
function inOrder(tasks: ScheduledTask[]): ScheduledTask[] {
  const at = (t: ScheduledTask) => (t.enabled && t.next_run_at ? Date.parse(t.next_run_at) : Infinity);
  return tasks.slice().sort((a, b) => (Number(b.running) - Number(a.running)) || (at(a) - at(b)) || a.name.localeCompare(b.name));
}

export default function TasksPage() {
  const tasks = useTaskStore(s => s.tasks);
  const tasksLoaded = useTaskStore(s => s.tasksLoaded);
  const tasksError = useTaskStore(s => s.tasksError);
  const schedulerEnabled = useTaskStore(s => s.schedulerEnabled);
  const limits = useTaskStore(s => s.limits);
  const fetchTasks = useTaskStore(s => s.fetchTasks);
  const openEditor = useTaskStore(s => s.openEditor);

  // Faster refresh while something runs (status + 上次 line change at its end).
  const anyRunning = tasks.some(t => t.running);
  useEffect(() => {
    fetchTasks();
    const t = setInterval(fetchTasks, anyRunning ? 8000 : 30000);
    return () => clearInterval(t);
  }, [fetchTasks, anyRunning]);

  const now = useNow(30_000);
  // Ordered when the page opens and when a task comes or goes: pausing one
  // must not send its row away from under the pointer.
  const ids = tasks.map(t => t.id).sort().join();
  const order = useMemo(() => inOrder(tasks).map(t => t.id), [ids]); // eslint-disable-line react-hooks/exhaustive-deps
  const ordered = order.map(id => tasks.find(t => t.id === id)).filter((t): t is ScheduledTask => !!t);

  const atLimit = !!limits && tasks.length >= limits.max_tasks;

  return (
    <Page>
      <PageHeader title="定时任务" note="到点自己做的事。结果存成对话，或者交给 Javis 在主线里处理。"
        actions={<>
          <NotificationToggle />
          <button onClick={() => openEditor({ draft: emptyDraft() })} disabled={atLimit}
                  title={atLimit ? `最多 ${limits?.max_tasks} 个定时任务` : undefined} className="btn-solid">
            <PlusIcon className="w-4 h-4" />新建
          </button>
        </>} />

      {!schedulerEnabled && (
        <p className="mb-5 flex items-start gap-2 text-[13px] text-warn">
          <AlertTriangleIcon className="w-4 h-4 flex-shrink-0 mt-0.5" />
          服务端调度器已关闭（DRA_SCHEDULER=0），不会按计划运行，仍可手动「立即运行」。
        </p>
      )}
      {tasksError && <p className="mb-5 text-[13px] text-bad">{tasksError}</p>}

      {!tasksLoaded ? (
        <div className="border-t border-line">
          {[0, 1, 2].map(i => <div key={i} className="h-[92px] border-b border-line animate-pulse"><div className="mt-6 h-6 w-40 rounded bg-wash" /></div>)}
        </div>
      ) : tasks.length === 0 ? (
        <>
          <p className="mb-4 text-[15px] text-ink2">还没有安排。从一个模板开始，或者直接跟 Javis 说「每天早上……」。</p>
          <TemplateGrid />
        </>
      ) : (
        <ul className="divide-y divide-line border-t border-line">
          {ordered.map(t => <TaskLine key={t.id} task={t} now={now} />)}
        </ul>
      )}

      {tasksLoaded && limits && tasks.length > 0 && (
        <p className="mt-6 text-xs text-ink3 num">{tasks.length} / {limits.max_tasks} 个</p>
      )}
    </Page>
  );
}
