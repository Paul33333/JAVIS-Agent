/**
 * The head of any conversation that is not the main line: its name, and one
 * line saying what it is — a task Javis sent out, a schedule's run, a
 * project's chat, an archived one — instead of a stack of banners.
 */
import { useEffect, useState, type ReactNode } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { openNewChat, useChatStore } from '../../store/chatStore';
import { useJavisStore } from '../../store/javisStore';
import { useProjectStore } from '../../store/projectStore';
import { useShareStore } from '../../store/shareStore';
import { useTaskStore } from '../../store/taskStore';
import { useResponsiveContext } from '../../contexts/ResponsiveContext';
import DesktopButton from './DesktopButton';
import JavisMiniToggle from '../javis/JavisMiniToggle';
import WorkspaceButton from './WorkspaceButton';
import { TASK_STATUS_LABEL, isLive, taskTone } from '../javis/JavisTasks';
import { ChevronLeftIcon, MenuIcon, PlusIcon, ShareIcon } from '../icons';

/** What can be done with the open conversation. */
export function ChatActions() {
  const id = useChatStore(s => s.currentConversationId);
  const title = useChatStore(s => s.conversations.find(c => c.id === s.currentConversationId)?.title ?? '');
  const hasMessages = useChatStore(s => s.messages.length > 0);
  const isStreaming = useChatStore(s => s.isStreaming);
  const isMainline = useJavisStore(s => !!s.mainlineId && s.mainlineId === id);
  const openShareDialog = useShareStore(s => s.openShareDialog);
  return (
    <>
      <WorkspaceButton />
      <DesktopButton />
      {isMainline && <JavisMiniToggle />}
      {hasMessages && (
        <button onClick={() => id && openShareDialog({ conversationId: id, title, scope: 'all' })}
                disabled={isStreaming || !id} title="分享" aria-label="分享" className="icon-btn hit">
          <ShareIcon className="w-[17px] h-[17px]" />
        </button>
      )}
    </>
  );
}

const LINK = 'underline decoration-line2 underline-offset-[3px] hover:text-ink hover:decoration-ink3 transition-colors';

function TaskMeta({ taskId }: { taskId: string }) {
  const task = useJavisStore(s => s.tasks.find(t => t.id === taskId));
  // Opening an ended task marks it seen.
  useEffect(() => {
    if (task && !isLive(task) && !task.seen) useJavisStore.getState().markTasksSeen([task.id]);
  }, [task]);
  return (
    <span data-testid="javis-task-banner">
      {task && <span className={`font-medium ${taskTone(task.status)}`}>{TASK_STATUS_LABEL[task.status]}</span>}
      {task ? ' · ' : ''}Javis 派出的任务{task && !task.full_access ? ' · 连接器只读' : ''}
    </span>
  );
}

function ScheduledMeta({ taskId }: { taskId: string }) {
  const task = useTaskStore(s => s.tasks.find(t => t.id === taskId));
  const loaded = useTaskStore(s => s.tasksLoaded);
  useEffect(() => { if (!loaded) useTaskStore.getState().fetchTasks(); }, [loaded]);
  return (
    <span>
      定时任务<Link to={`/tasks/${taskId}`} className={LINK}>{task ? `「${task.name}」` : ''}</Link>生成
      {task?.conversation_mode === 'continue' ? '，每次运行都延续这段对话' : ''}
    </span>
  );
}

function ProjectMeta({ projectId, draft }: { projectId: string; draft: boolean }) {
  const navigate = useNavigate();
  const project = useProjectStore(s => s.projects.find(p => p.id === projectId));
  if (!project) return null;
  const parts = [project.instructions.trim() ? '有指令' : '', project.file_count ? `${project.file_count} 份资料` : ''].filter(Boolean);
  return (
    <span>
      {draft ? '将归入项目' : '项目'}<Link to={`/projects/${projectId}`} className={LINK}>「{project.name}」</Link>
      {parts.length ? ` · ${parts.join('，')}，每轮都会带上` : ''}
      {!draft && <> · <button onClick={() => openNewChat(navigate, projectId)} className={LINK}>项目内新对话</button></>}
    </span>
  );
}

function ArchivedMeta({ id }: { id: string }) {
  const batch = useChatStore(s => s.batchConversations);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const restore = async () => {
    setBusy(true);
    setFailed(false);
    try {
      const res = await batch('unarchive', [id]);
      if (!res.done.includes(id)) setFailed(true);
    } catch { setFailed(true); } finally { setBusy(false); }
  };
  return (
    <span>
      {failed ? '恢复失败，请重试' : '已归档，发新消息会自动恢复'} ·{' '}
      <button onClick={restore} disabled={busy} className={`${LINK} disabled:opacity-40`}>恢复到列表</button>
    </span>
  );
}

export default function ChatHeader({ id }: { id: string | undefined }) {
  const navigate = useNavigate();
  const { setMobileSidebarOpen } = useResponsiveContext();
  const conv = useChatStore(s => (id ? s.conversations.find(c => c.id === id) : undefined));
  const draftProjectId = useChatStore(s => s.draftProjectId);
  const hasMainline = useJavisStore(s => !!s.mainlineId);
  const projectId = id ? conv?.project_id ?? null : draftProjectId;

  const meta: ReactNode[] = [];
  if (conv?.javis_task_id) meta.push(<TaskMeta key="t" taskId={conv.javis_task_id} />);
  if (conv?.scheduled_task_id) meta.push(<ScheduledMeta key="s" taskId={conv.scheduled_task_id} />);
  if (projectId) meta.push(<ProjectMeta key="p" projectId={projectId} draft={!id} />);
  if (id && conv?.archived) meta.push(<ArchivedMeta key="a" id={id} />);

  return (
    <header className="flex items-center gap-2 pl-2 md:pl-5 pr-2 md:pr-4 min-h-[56px] py-1.5 flex-shrink-0">
      {conv?.javis_task_id
        ? <button onClick={() => navigate('/javis')} title="回到后台" aria-label="回到后台" className="icon-btn hit -ml-1"><ChevronLeftIcon className="w-[18px] h-[18px]" /></button>
        : <button onClick={() => setMobileSidebarOpen(true)} aria-label="打开对话列表" className="icon-btn hit md:hidden"><MenuIcon className="w-[18px] h-[18px]" /></button>}
      <div className="chat-header-title flex-1 min-w-0">
        {(id || !hasMainline) && <h1 className="truncate text-[15px] font-semibold text-ink leading-6" title={conv?.title}>{conv?.title || ''}</h1>}
        {meta.length > 0 && (
          <p className="truncate text-xs text-ink3 leading-[18px]">
            {meta.map((m, i) => <span key={i}>{i > 0 && ' · '}{m}</span>)}
          </p>
        )}
      </div>
      <div className="flex items-center gap-0.5 touch:gap-2 flex-shrink-0">
        <ChatActions />
        {id && !conv?.javis_task_id && (
          <button onClick={() => openNewChat(navigate)} title="新的独立对话" aria-label="新的独立对话" className="icon-btn hit">
            <PlusIcon className="w-[18px] h-[18px]" />
          </button>
        )}
      </div>
    </header>
  );
}
