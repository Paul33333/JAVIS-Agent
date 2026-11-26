import { useEffect, useState } from 'react';
import { useMatch, useNavigate } from 'react-router-dom';
import { useProjectStore } from '../../store/projectStore';
import { LoaderIcon, FolderIcon, FolderOpenIcon, FolderPlusIcon, ChevronRightIcon } from '../icons';
import type { Conversation, Project } from '../../types';
import { useSidebarList } from './listContext';
import { isConversationDrag, useDropHighlight } from './utils';

const PROJECTS_OPEN_KEY = 'dra-sidebar-projects-open';
/** Per-project inline expansion, removed 2026-11-12 (see ProjectRow). */
const LEGACY_EXPANDED_KEY = 'dra-sidebar-projects-expanded';

/** One project, one line: name (→ its page, where its conversations are
    listed), and an activity roll-up of its conversations (spinner while one
    runs, a dot when one has an unseen result). A drop target for dragged
    conversations.

    No inline list of its conversations any more: they are in the time groups
    (tagged with the project). The inline list expanded itself whenever one
    of its conversations was opened and stayed expanded, so after a few days
    every project showed up to 5 rows + 查看全部 above 今天 — with 5 projects,
    今天 sat ~400px below a laptop's list (measured live, 2026-11-12). */
function ProjectRow({ project, convs, onOpen }: {
  project: Project; convs: Conversation[]; onOpen: () => void;
}) {
  const list = useSidebarList();
  const { activeId, dragIds } = list;
  const onPage = !!useMatch(`/projects/${project.id}`);
  const holdsActive = !!activeId && convs.some(c => c.id === activeId);
  const running = convs.some(c => c.running && c.id !== activeId);
  const unread = convs.find(c => c.unread && !c.running && c.id !== activeId)?.unread
    ? (convs.some(c => c.unread === 'failed' && !c.running && c.id !== activeId) ? 'failed' : 'done') : null;
  // Dropping the project's own conversations back onto it does nothing.
  const accepts = !!dragIds && dragIds.some(id => !convs.some(c => c.id === id));
  const { over, handlers, reset } = useDropHighlight(accepts, !!dragIds);

  return (
    <div>
      <div
        {...handlers}
        onDrop={e => {
          if (!accepts || !isConversationDrag(e)) return;
          e.preventDefault();
          reset();
          list.drop({ kind: 'project', projectId: project.id });
        }}
        className={`group/proj flex items-center gap-0.5 pr-1 rounded-lg border transition-colors
          ${over
            ? 'bg-accent-wash border-accent/30 ring-2 ring-accent/25'
            : onPage
              ? 'bg-wash2 border-transparent'
              : accepts
                ? 'border-dashed border-line2'
                : 'border-transparent hover:bg-wash2'}`}>
        <button onClick={onOpen} title={`${project.name}（打开项目页）`}
                className={`flex-1 min-w-0 flex items-center gap-2 pl-2.5 py-1.5 text-left text-[13px]
                  ${onPage || holdsActive || over ? 'text-ink font-medium' : 'text-ink2'}`}>
          {onPage || holdsActive || over
            ? <FolderOpenIcon className="w-3.5 h-3.5 flex-shrink-0 text-ink3" />
            : <FolderIcon className="w-3.5 h-3.5 flex-shrink-0 text-ink3" />}
          <span className={`truncate ${unread ? 'font-semibold text-ink' : ''}`}>{project.name}</span>
        </button>
        {over ? (
          <span className="flex-shrink-0 text-xs text-accent font-medium">移到这里</span>
        ) : running ? (
          <span title="项目内有研究进行中" aria-label="项目内有研究进行中" role="status" className="flex-shrink-0">
            <LoaderIcon className="w-3 h-3 text-accent animate-spin-slow" />
          </span>
        ) : unread ? (
          <span className={`flex-shrink-0 w-2 h-2 rounded-full ${unread === 'failed' ? 'bg-bad' : 'bg-accent'}`}
                role="status" aria-label={unread === 'failed' ? '项目内有运行失败，尚未查看' : '项目内有新结果，尚未查看'}
                title={unread === 'failed' ? '项目内有运行失败，尚未查看' : '项目内有新结果，尚未查看'} />
        ) : (
          <span className="flex-shrink-0 text-xs text-ink4 num">{convs.length || ''}</span>
        )}
      </div>
    </div>
  );
}

/** 项目 section: collapsible, one line per project, inline 新建项目.
    `convsByProject` holds only live (unarchived) rows. */
export default function ProjectsSection({ convsByProject, onNavigate }: {
  convsByProject: Record<string, Conversation[]>; onNavigate: () => void;
}) {
  const navigate = useNavigate();
  const { dragIds } = useSidebarList();
  const projects = useProjectStore(s => s.projects);
  const loaded = useProjectStore(s => s.loaded);
  const createProject = useProjectStore(s => s.createProject);
  const limits = useProjectStore(s => s.limits);
  const [open, setOpen] = useState(() => localStorage.getItem(PROJECTS_OPEN_KEY) !== '0');
  const [creating, setCreating] = useState(false);
  const [name, setName] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => { localStorage.removeItem(LEGACY_EXPANDED_KEY); }, []);

  const setOpenPersist = (v: boolean) => { localStorage.setItem(PROJECTS_OPEN_KEY, v ? '1' : '0'); setOpen(v); };
  const submit = async () => {
    const n = name.trim();
    if (!n) { setCreating(false); return; }
    setBusy(true);
    setError(null);
    try {
      const p = await createProject(n);
      setCreating(false);
      setName('');
      navigate(`/projects/${p.id}`);
      onNavigate();
    } catch (err) {
      setError(err instanceof Error ? err.message : '创建失败');
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="px-2 pb-1">
      {/* A section of the sidebar (a peer of 定时任务), not a date group like
          今天 — so it reads at 12px/stone-500, above the 11px group labels. */}
      <div className="flex items-center justify-between px-1 pt-3 pb-1"
           // Dragging a conversation over the collapsed header opens it, so
           // its projects become drop targets.
           onDragEnter={e => { if (dragIds && !open && projects.length && isConversationDrag(e)) setOpenPersist(true); }}>
        <button onClick={() => setOpenPersist(!open)} aria-expanded={open}
                className="flex items-center gap-1.5 text-xs text-ink3 select-none hover:text-ink">
          <ChevronRightIcon className={`w-3 h-3 transition-transform ${open ? 'rotate-90' : ''}`} />项目
          {!open && projects.length > 0 && <span className="font-normal normal-case">· {projects.length}</span>}
        </button>
        <button onClick={() => { setOpenPersist(true); setCreating(true); setError(null); }}
                title="新建项目" aria-label="新建项目"
                className="relative hit w-6 h-6 flex items-center justify-center rounded-md text-ink3 hover:text-ink hover:bg-wash2 transition-colors">
          <FolderPlusIcon className="w-3.5 h-3.5" />
        </button>
      </div>
      {open && (
        <div className="space-y-0.5">
          {creating && (
            <div className="px-1 py-1">
              <input
                autoFocus value={name} disabled={busy}
                maxLength={limits?.name_max_chars ?? 60}
                onChange={e => setName(e.target.value)}
                onKeyDown={e => {
                  if (e.key === 'Enter') submit();
                  if (e.key === 'Escape') { setCreating(false); setName(''); setError(null); }
                }}
                onBlur={() => { if (!name.trim() && !busy) setCreating(false); }}
                placeholder="项目名称，回车创建"
                aria-label="新项目名称"
                className="w-full text-xs px-2.5 py-1.5 rounded-lg border border-accent/30 bg-raised outline-none text-ink placeholder:text-ink4"
              />
              {error && <p className="mt-1 text-xs text-bad" role="alert">{error}</p>}
            </div>
          )}
          {loaded && projects.length === 0 && !creating && (
            <button onClick={() => setCreating(true)}
                    className="w-full text-left px-3 py-1.5 text-xs leading-relaxed text-ink3 hover:text-accent">
              把同一课题的对话归到一起，共享指令和资料
            </button>
          )}
          {projects.map(p => (
            <ProjectRow
              key={p.id} project={p} convs={convsByProject[p.id] || []}
              onOpen={() => { navigate(`/projects/${p.id}`); onNavigate(); }}
            />
          ))}
        </div>
      )}
    </div>
  );
}
