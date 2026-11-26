/**
 * 加入项目资料 — copy one of a conversation's result files into a project's
 * reference files, so later conversations in the project read it in
 * `project/`. A conversation already in a project adds straight to it;
 * otherwise a popover asks which project (the conversation is not moved).
 * A same-named file that came from elsewhere is a 409: the user picks
 * 替换 or 另存为副本. Re-adding the same output updates the earlier copy.
 */
import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useChatStore } from '../../store/chatStore';
import { type OutputRef, useProjectStore } from '../../store/projectStore';
import { CheckIcon, FolderIcon, FolderInputIcon, LoaderIcon } from '../icons';

type Phase =
  | { kind: 'pick' }
  | { kind: 'busy'; projectId: string }
  | { kind: 'conflict'; projectId: string; message: string }
  | { kind: 'done'; projectId: string; updated: boolean }
  | { kind: 'error'; projectId: string | null; message: string };

/** The settled result file `url` in a conversation's messages → its path
    (the key the server verifies), or null when it is not one. */
export function outputPathFor(conversationId: string | null, url: string): string | null {
  if (!conversationId || !/^https?:\/\//.test(url)) return null;
  const { messages, currentConversationId } = useChatStore.getState();
  if (currentConversationId !== conversationId) return null;
  for (let i = messages.length - 1; i >= 0; i--) {
    const m = messages[i];
    if (m.role !== 'assistant' || m.isStreaming || !m.filesUrl) continue;
    for (const [path, u] of Object.entries(m.filesUrl)) if (u === url) return path;
  }
  return null;
}

/** Room the popover needs below its button before it opens upward instead. */
const POPOVER_ROOM = 260;

function usePopoverPosition(anchor: React.RefObject<HTMLElement | null>, open: boolean) {
  const [pos, setPos] = useState<{ top?: number; bottom?: number; right: number } | null>(null);
  useLayoutEffect(() => {
    if (!open || !anchor.current) return;
    const place = () => {
      const r = anchor.current!.getBoundingClientRect();
      const right = Math.max(8, window.innerWidth - r.right);
      const below = window.innerHeight - r.bottom;
      // A button near the bottom of the screen (a long file list) opens up.
      setPos(below < POPOVER_ROOM && r.top > below
        ? { bottom: window.innerHeight - r.top + 6, right }
        : { top: r.bottom + 6, right });
    };
    place();
    window.addEventListener('resize', place);
    window.addEventListener('scroll', place, true);
    return () => {
      window.removeEventListener('resize', place);
      window.removeEventListener('scroll', place, true);
    };
  }, [open, anchor]);
  return pos;
}

export default function AddToProjectButton({ output, variant = 'icon', hideTrigger = false }: {
  output: OutputRef;
  /** icon: a square bordered button · ghost: a borderless file-card action ·
      pill: a labelled header button */
  variant?: 'icon' | 'ghost' | 'pill';
  /** No button (e.g. the output is already in the project) — but a popover
      still open keeps its anchor, so the success note is not cut short. */
  hideTrigger?: boolean;
}) {
  const homeProjectId = useChatStore(s => s.conversations.find(c => c.id === output.conversation_id)?.project_id ?? null);
  const projects = useProjectStore(s => s.projects);
  const loaded = useProjectStore(s => s.loaded);
  const fetchProjects = useProjectStore(s => s.fetchProjects);
  const addOutput = useProjectStore(s => s.addOutput);
  const home = projects.find(p => p.id === homeProjectId) || null;

  const [phase, setPhase] = useState<Phase | null>(null);
  const btnRef = useRef<HTMLButtonElement>(null);
  const popRef = useRef<HTMLDivElement>(null);
  const pos = usePopoverPosition(btnRef, phase !== null);

  useEffect(() => { if (!loaded) fetchProjects(); }, [loaded, fetchProjects]);

  // Outside click / Escape closes (not mid-request).
  useEffect(() => {
    if (!phase) return;
    const onDown = (e: MouseEvent) => {
      const t = e.target as Node;
      if (popRef.current?.contains(t) || btnRef.current?.contains(t)) return;
      setPhase(p => (p?.kind === 'busy' ? p : null));
    };
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') setPhase(p => (p?.kind === 'busy' ? p : null)); };
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onDown);
      document.removeEventListener('keydown', onKey);
    };
  }, [phase]);

  // A success note closes itself.
  useEffect(() => {
    if (phase?.kind !== 'done') return;
    const t = setTimeout(() => setPhase(null), 2600);
    return () => clearTimeout(t);
  }, [phase]);

  const add = async (projectId: string, onConflict: 'ask' | 'replace' | 'rename' = 'ask') => {
    setPhase({ kind: 'busy', projectId });
    try {
      const { updated } = await addOutput(projectId, output, onConflict);
      setPhase({ kind: 'done', projectId, updated });
    } catch (err) {
      const message = err instanceof Error ? err.message : '加入失败';
      setPhase((err as { status?: number }).status === 409
        ? { kind: 'conflict', projectId, message }
        : { kind: 'error', projectId, message });
    }
  };

  const onClick = (e: React.MouseEvent) => {
    e.stopPropagation();
    if (phase?.kind === 'busy') return;
    if (phase) { setPhase(null); return; }
    if (home) add(home.id);
    else setPhase({ kind: 'pick' });
  };

  const name = (id: string | null) => projects.find(p => p.id === id)?.name || '项目';
  const label = home ? `加入「${home.name}」资料` : '加入项目资料';
  const fileName = output.path.split('/').pop() || output.path;
  const smallBtn = 'px-2.5 py-1 text-xs rounded-lg transition-colors';

  if (hideTrigger && !phase) return null;
  return (
    <>
      <button
        ref={btnRef} type="button" onClick={onClick} title={label} aria-label={`${label}：${fileName}`}
        aria-haspopup="dialog" aria-expanded={phase !== null}
        aria-hidden={hideTrigger || undefined} tabIndex={hideTrigger ? -1 : undefined}
        className={(hideTrigger ? 'invisible ' : '') + (variant === 'icon'
          ? 'flex-shrink-0 w-[34px] h-[34px] flex items-center justify-center rounded-lg border border-line2 bg-raised text-ink2 hover:text-accent hover:bg-wash transition-colors'
          : variant === 'ghost'
          ? 'relative hit flex-shrink-0 w-7 h-7 flex items-center justify-center rounded-md text-ink3 hover:text-accent hover:bg-wash transition-colors'
          : 'flex items-center gap-1 px-2.5 py-1 rounded-lg border border-line text-xs text-ink2 hover:bg-wash hover:text-accent transition-colors')}
      >
        {phase?.kind === 'busy'
          ? <LoaderIcon className="w-3.5 h-3.5 animate-spin-slow" />
          : phase?.kind === 'done'
            ? <CheckIcon className="w-3.5 h-3.5 text-ok" />
            : <FolderInputIcon className="w-3.5 h-3.5" />}
        {variant === 'pill' && <span>加入项目</span>}
      </button>

      {phase && pos && createPortal(
        <div
          ref={popRef} role="dialog" aria-label="加入项目资料"
          onClick={e => e.stopPropagation()}
          style={pos}
          className="fixed z-[60] w-72 max-w-[calc(100vw-16px)] p-3 rounded-xl border border-line bg-raised shadow-xl animate-fade-in text-xs"
        >
          {phase.kind === 'pick' && (
            <>
              <div className="font-semibold text-ink mb-1">加入哪个项目的资料？</div>
              <p className="text-xs text-ink3 mb-2 leading-relaxed">
                项目内的对话每一轮都能在 <code>project/</code> 中读到它。本对话不会被移动。
              </p>
              {projects.length === 0 ? (
                <p className="py-3 text-center text-ink3">还没有项目 — 在对话列表的「项目」中新建一个</p>
              ) : (
                <ul className="max-h-56 overflow-y-auto -mx-1">
                  {projects.map(p => (
                    <li key={p.id}>
                      <button onClick={() => add(p.id)}
                              className="w-full flex items-center gap-2 px-2 py-1.5 rounded-lg text-left text-ink2 hover:bg-wash">
                        <FolderIcon className="w-3.5 h-3.5 flex-shrink-0 text-accent" />
                        <span className="flex-1 truncate">{p.name}</span>
                        <span className="text-xs text-ink3 num">{p.file_count} 份</span>
                      </button>
                    </li>
                  ))}
                </ul>
              )}
            </>
          )}
          {phase.kind === 'busy' && (
            <div className="flex items-center gap-2 text-ink2">
              <LoaderIcon className="w-3.5 h-3.5 animate-spin-slow" />正在加入「{name(phase.projectId)}」…
            </div>
          )}
          {phase.kind === 'done' && (
            <div role="status">
              <div className="flex items-center gap-1.5 font-semibold text-ok">
                <CheckIcon className="w-3.5 h-3.5" />{phase.updated ? '已更新' : '已加入'}「{name(phase.projectId)}」资料
              </div>
              <p className="mt-1 text-xs text-ink3">项目内对话的下一轮起可在 project/ 中读取</p>
            </div>
          )}
          {phase.kind === 'conflict' && (
            <div role="alert">
              <div className="text-ink leading-relaxed">{phase.message}</div>
              <div className="mt-2.5 flex justify-end gap-1.5">
                <button onClick={() => setPhase(null)}
                        className={`${smallBtn} text-ink2 hover:bg-wash`}>取消</button>
                <button onClick={() => add(phase.projectId, 'rename')}
                        className={`${smallBtn} border border-line text-ink2 hover:bg-wash`}>另存为副本</button>
                <button onClick={() => add(phase.projectId, 'replace')}
                        className={`${smallBtn} bg-solid hover:bg-solid2 text-onsolid font-semibold`}>替换</button>
              </div>
            </div>
          )}
          {phase.kind === 'error' && (
            <div role="alert" className="text-bad leading-relaxed">{phase.message}</div>
          )}
        </div>,
        document.body,
      )}
    </>
  );
}
