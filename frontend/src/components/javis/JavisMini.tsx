/**
 * What the Javis mini window shows (javis.md §P3.33): the live core, one
 * sentence, what is being asked, and the tasks that matter now — waiting on
 * the owner, then results to open, then work (`miniTasks`). Read-only: every
 * click leads to the page in the main window, where things are answered.
 * Mounted once in the app shell; the window itself is `useMiniStore`.
 */
import { useEffect, useState } from 'react';
import { createPortal } from 'react-dom';
import { useNavigate } from 'react-router-dom';
import { useChatStore } from '../../store/chatStore';
import { useJavisStore, type JavisTask } from '../../store/javisStore';
import { useMiniStore } from '../../store/miniStore';
import { miniTasks, selectModelMissing, statusLine, taskMinutes } from '../../utils/javisStatus';
import JavisMark, { useJavisReady, useJavisState } from './JavisMark';
import { TASK_STATUS_LABEL, TaskStatusIcon, isLive } from './JavisTasks';

const TICK_MS = 30_000;

function TaskNote({ task }: { task: JavisTask }) {
  if (task.waiting) {
    return <span className="text-xs font-medium flex-shrink-0 text-warn">等你</span>;
  }
  if (isLive(task)) {
    return <span className="text-xs flex-shrink-0 num text-ink2">{task.status === 'queued' ? TASK_STATUS_LABEL.queued : taskMinutes(task, Date.now())}</span>;
  }
  return <span className={`text-xs flex-shrink-0 ${task.status === 'done' ? 'text-ok' : 'text-ink2'}`}>
    {task.status === 'done' ? '看结果' : TASK_STATUS_LABEL[task.status]}
  </span>;
}

function MiniBody({ mainlineId, go }: { mainlineId: string; go: (path: string) => void }) {
  const summary = useJavisStore(s => s.summary);
  const tasks = useJavisStore(s => s.tasks);
  const unread = useJavisStore(s => s.unread);
  const mainlineRunning = useChatStore(s => !!s.conversations.find(c => c.id === mainlineId)?.running);
  const modelMissing = useChatStore(selectModelMissing);
  const state = useJavisState() ?? 'idle';
  const ready = useJavisReady() > 0;
  // The minutes move on their own.
  const [, tick] = useState(0);
  useEffect(() => {
    const t = setInterval(() => tick(n => n + 1), TICK_MS);
    return () => clearInterval(t);
  }, []);

  const { shown, more } = miniTasks(tasks);
  const ask = summary?.waiting?.[0];
  const notice = ask ? undefined : unread[0];
  const detail = ask?.prompt ?? notice?.text;
  const sentence = statusLine({
    summary, offline: state === 'offline', unread: unread.length, mainlineRunning, modelMissing, headOnly: shown.length > 0,
  });
  const tone = state === 'alert' ? 'text-warn'
    : state === 'offline' ? 'text-ink2' : 'text-accent';
  return (
    <div data-testid="javis-mini"
         className={`h-screen flex flex-col px-3 py-2.5 overflow-y-auto select-none bg-raised text-ink ${shown.length ? '' : 'justify-center'}`}>
      <button onClick={() => go(`/chat/${ask?.conversation_id ?? notice?.conversation_id ?? mainlineId}`)}
              className="flex items-center gap-3 text-left flex-shrink-0 rounded-lg">
        <JavisMark size={40} state={state} ready={ready} />
        <span className="min-w-0 flex-1">
          <span className={`block text-[13px] font-semibold leading-5 line-clamp-2 ${tone}`}>{sentence}</span>
          {detail && (
            <span className="block mt-0.5 text-xs leading-4 line-clamp-2 text-ink2">{detail}</span>
          )}
        </span>
      </button>
      {shown.length > 0 && (
        <div className="mt-2 pt-1.5 border-t border-line space-y-px">
          {shown.map(t => (
            <button key={t.id} onClick={() => go(t.conversation_id ? `/chat/${t.conversation_id}` : '/javis?tab=tasks')}
                    className="w-full flex items-center gap-2 px-1.5 py-1 rounded-md text-xs hover:bg-wash">
              <TaskStatusIcon status={t.status} className="w-3.5 h-3.5 flex-shrink-0" />
              <span className="flex-1 min-w-0 truncate text-left">{t.title}</span>
              <TaskNote task={t} />
            </button>
          ))}
          {more > 0 && (
            <button onClick={() => go('/javis?tab=tasks')}
                    className="px-1.5 pt-0.5 text-xs text-ink2 hover:underline">还有 {more} 个</button>
          )}
        </div>
      )}
    </div>
  );
}

export default function JavisMini() {
  const navigate = useNavigate();
  const mainlineId = useJavisStore(s => s.mainlineId);
  const win = useMiniStore(s => s.win);
  // Leaving the app shell (signing out) takes the window along.
  useEffect(() => () => useMiniStore.getState().close(), []);
  if (!win || !mainlineId) return null;
  const go = (path: string) => { window.focus(); navigate(path); };
  return createPortal(<MiniBody mainlineId={mainlineId} go={go} />, win.document.body);
}
