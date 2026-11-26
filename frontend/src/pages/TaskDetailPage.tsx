/**
 * /tasks/:taskId — one scheduled task: its configuration, the next fires and
 * the run history. Every fired run is an ordinary conversation; clicking a
 * run opens it (live, if it is still running — the chat page re-attaches).
 */
import { useCallback, useEffect, useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';
import { useProjectStore } from '../store/projectStore';
import MarkdownContent from '../components/markdown/MarkdownContent';
import { useTaskStore } from '../store/taskStore';
import type { TaskRun } from '../types';
import { MODE_LABELS, describeSchedule, formatFireTime, formatRelative } from '../utils/schedule';
import { EnabledSwitch, RunRow, TaskStateBadges } from '../components/tasks/TaskBits';
import {
  AlertTriangleIcon, ArrowRightIcon, ChevronLeftIcon, FolderIcon, LoaderIcon, PencilIcon, PlayIcon, Trash2Icon,
} from '../components/icons';

export default function TaskDetailPage() {
  const { taskId } = useParams<{ taskId: string }>();
  const navigate = useNavigate();
  const detail = useTaskStore(s => (taskId ? s.details[taskId] : undefined));
  const fetchTask = useTaskStore(s => s.fetchTask);
  const updateTask = useTaskStore(s => s.updateTask);
  const deleteTask = useTaskStore(s => s.deleteTask);
  const runTask = useTaskStore(s => s.runTask);
  const markRead = useTaskStore(s => s.markRead);
  const openEditor = useTaskStore(s => s.openEditor);
  const editor = useTaskStore(s => s.editor);
  const projectId = detail?.task.project_id;
  const project = useProjectStore(s => (projectId ? s.projects.find(p => p.id === projectId) : undefined));

  const [loadError, setLoadError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [confirmDelete, setConfirmDelete] = useState(false);

  const refresh = useCallback(async () => {
    if (!taskId) return;
    try {
      await fetchTask(taskId);
      setLoadError(null);
    } catch (err) {
      setLoadError(err instanceof Error ? err.message : '加载失败');
    }
  }, [taskId, fetchTask]);

  const running = !!detail?.task.running;
  useEffect(() => {
    refresh();
    const t = setInterval(refresh, running ? 5000 : 30000);
    return () => clearInterval(t);
  }, [refresh, running]);

  // Closing the editor after a save: the upcoming list depends on the schedule.
  useEffect(() => { if (!editor) refresh(); }, [editor]); // eslint-disable-line react-hooks/exhaustive-deps

  const act = useCallback(async (fn: () => Promise<unknown>) => {
    setBusy(true);
    setActionError(null);
    try { await fn(); } catch (err) {
      setActionError(err instanceof Error ? err.message : '操作失败');
    } finally { setBusy(false); }
  }, []);

  const openRun = useCallback((run: TaskRun) => {
    if (!run.conversation_id) return;
    if (!run.read) markRead({ run_ids: [run.id] });
    navigate(`/chat/${run.conversation_id}`);
  }, [markRead, navigate]);

  if (!detail) {
    return (
      <div className="flex-1 flex items-center justify-center text-sm text-ink3">
        {loadError ? (
          <div className="text-center space-y-3">
            <div>{loadError === 'Task not found' ? '该任务不存在或已被删除' : loadError}</div>
            <Link to="/tasks" className="text-accent hover:underline text-xs">返回定时任务</Link>
          </div>
        ) : '加载中...'}
      </div>
    );
  }

  const { task, runs, upcoming } = detail;
  const unread = runs.filter(r => !r.read).length;

  return (
    <div className="flex-1 min-w-0 overflow-y-auto">
      <div className="page-col pb-16 pt-5 md:pt-8">
        <div className="flex items-center gap-2 mb-4">
          <Link to="/tasks" className="inline-flex items-center gap-1 text-xs text-ink3 hover:text-ink2 transition-colors">
            <ChevronLeftIcon className="w-3.5 h-3.5" />定时任务
          </Link>
        </div>

        {/* Header */}
        <div className="pt-5 pb-8">
          <div className="flex items-start gap-3">
            <div className="flex-1 min-w-0">
              <div className="flex flex-wrap items-center gap-2">
                <h1 className="text-[22px] md:text-[26px] leading-tight font-semibold tracking-tight text-ink break-words">{task.name}</h1>
                <TaskStateBadges task={task} />
              </div>
              <div className="mt-1.5 flex flex-wrap items-center gap-x-1.5 gap-y-0.5 text-[13px] text-ink2">
                {describeSchedule(task.schedule)}
                <span className="text-ink4">·</span>
                <span>{task.timezone}</span>
                <span className="text-ink4">·</span>
                <span title={MODE_LABELS[task.conversation_mode].hint}>{MODE_LABELS[task.conversation_mode].title}</span>
                {project && (
                  <>
                    <span className="text-ink4">·</span>
                    <Link to={`/projects/${project.id}`}
                          className="inline-flex items-center gap-1 text-accent hover:underline">
                      <FolderIcon className="w-3 h-3" />{project.name}
                    </Link>
                  </>
                )}
              </div>
            </div>
            <EnabledSwitch task={task} busy={busy} onToggle={en => act(() => updateTask(task.id, { enabled: en }))} />
          </div>

          {task.disabled_reason && (
            <div className="mt-3 flex items-start gap-2 px-3 py-2 rounded-lg bg-warn-wash text-[13px] text-warn">
              <AlertTriangleIcon className="w-4 h-4 flex-shrink-0" />
              <span>{task.disabled_reason}。查看下方失败记录，修改后重新启用即可。</span>
            </div>
          )}

          <div className="mt-4 flex flex-wrap items-center gap-2">
            {task.running ? (
              <button
                onClick={() => task.active_run?.conversation_id && navigate(`/chat/${task.active_run.conversation_id}`)}
                className="btn-line text-accent"
              >
                <LoaderIcon className="w-3.5 h-3.5 animate-spin-slow" />运行中 · 查看实时进度
              </button>
            ) : (
              <button
                onClick={() => act(async () => {
                  const res = await runTask(task.id);
                  navigate(`/chat/${res.conversation_id}`);
                })}
                disabled={busy}
                className="btn-solid"
              >
                <PlayIcon className="w-3.5 h-3.5" />立即运行
              </button>
            )}
            <button
              onClick={() => openEditor({
                task,
                draft: {
                  name: task.name, prompt: task.prompt, schedule: task.schedule, timezone: task.timezone,
                  conversation_mode: task.conversation_mode, enabled: task.enabled,
                  project_id: task.project_id, skills: task.skills || [],
                  connectors: task.connectors || [],
                },
              })}
              className="btn-line"
            >
              <PencilIcon className="w-3.5 h-3.5" />编辑
            </button>
            {task.origin_conversation_id && (
              <Link to={`/chat/${task.origin_conversation_id}`} title="这个任务是在这段对话里由 Javis 提议、你确认创建的"
                    className="btn-line">
                来源对话<ArrowRightIcon className="w-3.5 h-3.5" />
              </Link>
            )}
            {task.conversation_mode === 'continue' && task.conversation_id && (
              <Link to={`/chat/${task.conversation_id}`}
                    className="btn-line">
                打开任务对话<ArrowRightIcon className="w-3.5 h-3.5" />
              </Link>
            )}
            <div className="flex-1" />
            {confirmDelete ? (
              <span className="flex items-center gap-2 text-xs text-ink2">
                删除任务和运行记录？（已生成的对话会保留）
                <button onClick={() => setConfirmDelete(false)} className="btn-quiet btn-sm">取消</button>
                <button
                  onClick={() => act(async () => { await deleteTask(task.id); navigate('/tasks', { replace: true }); })}
                  className="btn btn-sm bg-bad text-page"
                >
                  确认删除
                </button>
              </span>
            ) : (
              <button onClick={() => setConfirmDelete(true)}
                      className="btn-quiet hover:text-bad">
                <Trash2Icon className="w-3.5 h-3.5" />删除
              </button>
            )}
          </div>
          {actionError && <div className="mt-2 text-xs text-bad" role="alert">{actionError}</div>}
        </div>

        {/* Prompt + upcoming */}
        <div className="grid md:grid-cols-[1fr_200px] gap-x-12 border-t border-line pt-6 pb-8">
          <section className="min-w-0">
            <h2 className="text-[13px] text-ink3 mb-2">任务内容</h2>
            <div className="[&_.md-body]:text-[15px]"><MarkdownContent content={task.prompt} breaks /></div>
          </section>
          <section className="min-w-0">
            <h2 className="text-[13px] text-ink3 mb-2">接下来</h2>
            {task.enabled && upcoming.length > 0 ? (
              <ol className="space-y-2">
                {upcoming.map(r => (
                  <li key={r} className="text-[13px] num">
                    <div className="flex items-center gap-2 text-ink2">
                                            {formatFireTime(r)}
                    </div>
                    <div className="text-xs text-ink3">{formatRelative(r)}</div>
                  </li>
                ))}
              </ol>
            ) : (
              <div className="text-xs text-ink3">{task.enabled ? '不会再运行' : '任务已暂停'}</div>
            )}
          </section>
        </div>

        {/* Runs */}
        <section className="border-t border-line pt-6">
          <div className="flex items-center justify-between mb-2.5">
            <h2 className="text-base font-semibold text-ink">
              运行记录 <span className="text-xs font-normal text-ink3">（最近 {runs.length} 次）</span>
            </h2>
            {unread > 0 && (
              <button onClick={async () => { await markRead({ task_id: task.id }); refresh(); }}
                      className="text-xs text-accent hover:underline">
                全部标为已读（{unread}）
              </button>
            )}
          </div>
          {runs.length === 0 ? (
            <div className="py-8 text-[13px] text-ink3">
              还没有运行过 · {task.enabled && task.next_run_at ? `将于 ${formatFireTime(task.next_run_at)} 首次运行` : '点「立即运行」试一次'}
            </div>
          ) : (
            <div className="divide-y divide-line">
              {runs.map(r => <RunRow key={r.id} run={r} onOpen={openRun} onStopped={refresh} />)}
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
