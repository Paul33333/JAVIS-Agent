/**
 * Files Javis hands the owner (javis.md §P3.19): a notice's attachments
 * (`dra-notify --file`) and a finished task's result files. Each chip opens
 * the file where it lives — a task's file from the task's own conversation,
 * the original, never the main line's reading copy — in the preview panel.
 */
import { useEffect, useState } from 'react';
import { Link, useLocation, useNavigate } from 'react-router-dom';
import { useChatStore } from '../../store/chatStore';
import { useJavisStore, type JavisTask } from '../../store/javisStore';
import { api } from '../../store/taskStore';
import { ArrowRightIcon, ChevronRightIcon, FileTypeIcon } from '../icons';

export interface JavisFile {
  conversation_id: string;
  path: string;
  name: string;
}

export const workspaceFileUrl = (conversationId: string, path: string) =>
  `/api/workspace-file/${conversationId}?path=${encodeURIComponent(path)}`;

export default function JavisFileChips({ files, onOpen, className = '' }: {
  files: JavisFile[]; onOpen?: () => void; className?: string;
}) {
  const navigate = useNavigate();
  const location = useLocation();
  if (!files.length) return null;
  const open = (f: JavisFile) => {
    // The preview panel opens beside a conversation and beside the 后台 page:
    // from anywhere else, open the main line under it.
    const mainline = useJavisStore.getState().mainlineId;
    const here = location.pathname.startsWith('/chat/') || location.pathname === '/javis';
    if (!here && mainline) navigate(`/chat/${mainline}`);
    useChatStore.getState().openPreview(f.name, workspaceFileUrl(f.conversation_id, f.path));
    onOpen?.();
  };
  return (
    <div className={`flex flex-wrap gap-1.5 ${className}`}>
      {files.map(f => (
        <button key={`${f.conversation_id}:${f.path}`} onClick={() => open(f)} title={f.path}
                className="flex items-center gap-1.5 max-w-full h-7 px-2.5 rounded-lg border border-line text-xs text-ink2 hover:text-ink hover:bg-wash transition-colors">
          <FileTypeIcon name={f.name} className="w-3.5 h-3.5" />
          <span className="truncate">{f.name}</span>
        </button>
      ))}
    </div>
  );
}

/** The conversation holding task `taskId`'s file `path`, when the file is
    known to exist: the main line holds a reading copy of it (its manifest has
    `tasks/<id>/<path>`), or it is one of the task's result files. Read at
    resolve time — no subscription in every message bubble. */
export function taskFileConversation(
  taskId: string, path: string, manifest: Record<string, unknown> | undefined,
): string | null {
  const task = useJavisStore.getState().tasks.find(t => t.id === taskId);
  const conv = task?.conversation_id
    ?? useChatStore.getState().conversations.find(c => c.javis_task_id === taskId)?.id ?? null;
  if (!conv) return null;
  const known = !!manifest && `tasks/${taskId}/${path}` in manifest;
  return known || task?.files.includes(path) ? conv : null;
}

const OUTPUTS_TASKS = 50;
/** The newest tasks listed; a result not opened yet is listed too, up to
    `OUTPUTS_SHOWN_MAX` rows in all. The rest is on the 后台 page. */
const OUTPUTS_SHOWN = 3;
const OUTPUTS_SHOWN_MAX = 6;

/** The tasks the panel lists: the newest few and those with a result not
    opened yet, newest first. A list of every task once stood above the main
    line's own files and grew with each task (40 rows after three weeks). */
export function outputsShown(tasks: JavisTask[]): JavisTask[] {
  return tasks.filter((t, i) => i < OUTPUTS_SHOWN || !t.seen).slice(0, OUTPUTS_SHOWN_MAX);
}

/** The main line's workspace panel, top: the latest tasks' result files,
    read from the task's own workspace — always the current original
    (javis.md §P3.19). Folded to one line per task, the rest one click away on
    the 后台 page, so the main line's own files below stay in view. The main
    line's own `tasks/` (reading copies) is left out of the tree below.
    Re-read when the store's task list changes (a task ended or was sent more
    work). */
export function JavisTaskOutputs() {
  const stripTasks = useJavisStore(s => s.tasks);
  const [tasks, setTasks] = useState<JavisTask[] | null>(null);
  const [open, setOpen] = useState<Set<string>>(new Set());
  useEffect(() => {
    let alive = true;
    api<{ tasks: JavisTask[] }>(`/javis/tasks?view=all&limit=${OUTPUTS_TASKS}`)
      .then(r => { if (alive) setTasks(r.tasks.filter(t => t.files.length && t.conversation_id)); })
      .catch(() => { if (alive) setTasks(t => t ?? []); });
    return () => { alive = false; };
  }, [stripTasks]);
  if (!tasks?.length) return null;
  const shown = outputsShown(tasks);
  const more = tasks.length - shown.length;
  const toggle = (id: string) => setOpen(prev => {
    const next = new Set(prev);
    if (next.has(id)) next.delete(id); else next.add(id);
    return next;
  });
  return (
    <div className="mb-2 pb-2 border-b border-line" data-testid="javis-task-outputs">
      <div className="flex items-baseline gap-2 px-2 pt-1 pb-1.5 text-xs">
        <span className="font-medium text-ink3">任务成果 · 任务里的原件</span>
        {more > 0 && (
          <Link to="/javis" title="后台的任务页列出每个任务和它的成果"
                className="ml-auto flex items-center gap-0.5 text-ink3 hover:text-accent">
            全部在后台<ArrowRightIcon className="w-3 h-3" />
          </Link>
        )}
      </div>
      {shown.map(t => {
        const expanded = open.has(t.id);
        return (
          <div key={t.id}>
            <div className="group flex items-center gap-1 px-2 py-1 rounded-md hover:bg-wash">
              <button onClick={() => toggle(t.id)} aria-expanded={expanded}
                      className="flex-1 min-w-0 flex items-center gap-1.5 text-left text-[13px] text-ink">
                <ChevronRightIcon className={`w-3 h-3 flex-shrink-0 text-ink3 transition-transform ${expanded ? 'rotate-90' : ''}`} />
                <span className="truncate">{t.title}</span>
                {!t.seen && t.status === 'done' && <span className="flex-shrink-0 text-xs font-medium text-ok" title="还没打开看过">新结果</span>}
                <span className="flex-shrink-0 text-xs text-ink3">{t.files.length}</span>
              </button>
              <Link to={`/chat/${t.conversation_id}`} title="打开任务对话"
                    className="flex-shrink-0 flex items-center gap-0.5 text-xs text-ink3 hover:text-accent opacity-0 group-hover:opacity-100">
                任务<ArrowRightIcon className="w-3 h-3" />
              </Link>
            </div>
            {expanded && t.files.map(p => {
              const name = p.slice(p.lastIndexOf('/') + 1);
              return (
                <button key={p} title={p}
                        onClick={() => useChatStore.getState().openPreview(name, workspaceFileUrl(t.conversation_id!, p))}
                        className="w-full flex items-center gap-2 pl-8 pr-2 py-1 rounded-md text-left text-[13px] text-ink2 hover:bg-wash">
                  <FileTypeIcon name={name} className="w-3.5 h-3.5" />
                  <span className="truncate">{name}</span>
                </button>
              );
            })}
          </div>
        );
      })}
    </div>
  );
}
