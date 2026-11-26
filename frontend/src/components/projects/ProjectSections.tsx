/**
 * Project page sections beyond the project's own settings: the result files
 * its conversations produced (产出 — one click copies one into the project's
 * files), its scheduled tasks, and its conversations with an in-project
 * content search.
 */
import { useEffect, useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useConversationSearch, SEARCH_MIN_CHARS } from '../../hooks/useConversationSearch';
import { formatBytes, useProjectStore } from '../../store/projectStore';
import { useTaskStore } from '../../store/taskStore';
import type { Conversation, Project, ProjectOutput } from '../../types';
import { describeSchedule, emptyDraft, formatFireTime } from '../../utils/schedule';
import AddToProjectButton from './AddToProject';
import Highlight from '../markdown/Highlight';
import { formatShareTime } from '../share/ShareManager';
import { TaskStateBadges } from '../tasks/TaskBits';
import {
  ArchiveIcon, ArrowRightIcon, CalendarClockIcon, CheckIcon, FileTypeIcon, LoaderIcon, PlusIcon, RefreshCwIcon, SearchIcon, XIcon,
} from '../icons';

/** A section of a page: a hairline and its own air, not a box. */
export const card = 'border-t border-line';
export const sectionTitle = 'text-base font-semibold text-ink';

export interface PreviewTarget {
  name: string;
  url: string;
  /** A conversation output: the preview header offers 加入项目. */
  output?: { conversation_id: string; path: string; url: string };
}

const OUTPUTS_SHOWN = 8;

// ── 产出 ───────────────────────────────────────────────────────────────────

function OutputRow({ o, onPreview }: { o: ProjectOutput; onPreview: (t: PreviewTarget) => void }) {
  const navigate = useNavigate();
  const output = { conversation_id: o.conversation_id, path: o.path, url: o.url };
  const pf = o.project_file;
  return (
    <li className="group/out flex items-center gap-2.5 px-3 py-2 rounded-xl hover:bg-wash">
      <FileTypeIcon name={o.name} className="w-4 h-4" />
      <button onClick={() => onPreview({ name: o.path, url: o.url, output })}
              className="flex-1 min-w-0 text-left" title={`预览 ${o.path}`}>
        <div className="truncate text-[13px] text-ink">{o.name}</div>
        <div className="text-xs text-ink3 truncate">
          {o.size != null && <>{formatBytes(o.size)} · </>}{formatShareTime(o.created_at)}
          {o.versions > 1 && <> · 共 {o.versions} 版</>}
        </div>
      </button>
      {pf && (
        <span className={`flex-shrink-0 inline-flex items-center gap-1 px-1.5 py-0.5 rounded-md text-xs font-semibold ${
          pf.current
            ? 'bg-ok-wash text-ok'
            : 'bg-warn-wash text-warn'
        }`} title={pf.current ? `项目资料中的「${pf.name}」就是这一版` : `项目资料中的「${pf.name}」是旧版本`}>
          {pf.current ? <><CheckIcon className="w-3 h-3" />已在资料中</> : '资料是旧版'}
        </span>
      )}
      <button onClick={() => navigate(`/chat/${o.conversation_id}`, { state: { jumpTurn: o.turn } })}
              className="flex-shrink-0 w-7 h-7 flex items-center justify-center rounded-lg text-ink3 hover:text-ink2 hover:bg-wash md:opacity-0 md:group-hover/out:opacity-100 focus:opacity-100 transition"
              title="跳到产出它的那一轮" aria-label={`跳到产出 ${o.name} 的对话`}>
        <ArrowRightIcon className="w-3.5 h-3.5" />
      </button>
      <AddToProjectButton output={output} hideTrigger={!!pf?.current} />
    </li>
  );
}

export function OutputsCard({ project, onPreview }: { project: Project; onPreview: (t: PreviewTarget) => void }) {
  const entry = useProjectStore(s => s.outputs[project.id]);
  const fetchOutputs = useProjectStore(s => s.fetchOutputs);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [expanded, setExpanded] = useState(false);

  const load = () => {
    setLoading(true);
    setError(null);
    fetchOutputs(project.id)
      .catch(err => setError(err instanceof Error ? err.message : '加载失败'))
      .finally(() => setLoading(false));
  };
  useEffect(load, [project.id, project.conversation_count]); // eslint-disable-line react-hooks/exhaustive-deps

  const items = entry?.items || [];
  const shown = expanded ? items : items.slice(0, OUTPUTS_SHOWN);
  // Grouped by conversation, in the order they first appear (newest first).
  const groups = useMemo(() => {
    const out: { id: string; title: string; items: ProjectOutput[] }[] = [];
    const at: Record<string, number> = {};
    for (const o of shown) {
      if (at[o.conversation_id] == null) {
        at[o.conversation_id] = out.length;
        out.push({ id: o.conversation_id, title: o.title, items: [] });
      }
      out[at[o.conversation_id]].items.push(o);
    }
    return out;
  }, [shown]);

  return (
    <section className={`${card} pt-6 pb-9`}>
      <div className="flex items-center justify-between gap-2 mb-1">
        <h2 className={sectionTitle}>产出</h2>
        <button onClick={load} disabled={loading} title="刷新" aria-label="刷新产出"
                className="w-7 h-7 flex items-center justify-center rounded-lg text-ink3 hover:text-ink2 hover:bg-wash disabled:opacity-50">
          <RefreshCwIcon className={`w-3.5 h-3.5 ${loading ? 'animate-spin-slow' : ''}`} />
        </button>
      </div>
      <p className="text-xs text-ink3 leading-relaxed mb-3">
        项目内对话写进 <code className="px-1 rounded bg-wash text-xs">outputs/</code> 的结果文件，每个文件显示最新一版。
        加入项目资料后，之后的对话都能读到它。
      </p>
      {error && <div className="mb-2 text-xs text-bad" role="alert">{error}</div>}
      {!entry ? (
        !error && <div className="h-16 rounded-xl bg-wash animate-pulse" />
      ) : items.length === 0 ? (
        <p className="py-6 text-center text-xs text-ink3">项目内的对话还没有产出结果文件</p>
      ) : (
        <div className="space-y-3">
          {groups.map(g => (
            <div key={g.id}>
              <div className="px-3 mb-0.5 text-xs font-medium text-ink3 truncate">
                {g.title || '新对话'}
              </div>
              <ul className="-mx-1 space-y-0.5">
                {g.items.map(o => <OutputRow key={`${o.conversation_id}:${o.path}`} o={o} onPreview={onPreview} />)}
              </ul>
            </div>
          ))}
          {items.length > OUTPUTS_SHOWN && (
            <button onClick={() => setExpanded(e => !e)}
                    className="w-full py-1.5 text-xs text-ink2 hover:text-ink rounded-lg hover:bg-wash">
              {expanded ? '收起' : `展开全部（共 ${items.length} 个${entry.truncated ? '+' : ''}）`}
            </button>
          )}
        </div>
      )}
    </section>
  );
}

// ── 定时任务 ────────────────────────────────────────────────────────────────

export function TasksCard({ project }: { project: Project }) {
  const navigate = useNavigate();
  const tasks = useTaskStore(s => s.tasks);
  const loaded = useTaskStore(s => s.tasksLoaded);
  const fetchTasks = useTaskStore(s => s.fetchTasks);
  const openEditor = useTaskStore(s => s.openEditor);
  const limits = useTaskStore(s => s.limits);
  useEffect(() => { if (!loaded) fetchTasks(); }, [loaded, fetchTasks]);

  const mine = tasks.filter(t => t.project_id === project.id);
  const atLimit = !!limits && tasks.length >= limits.max_tasks;

  return (
    <section className={`${card} pt-6 pb-9`}>
      <div className="flex items-center justify-between gap-2 mb-1">
        <h2 className={sectionTitle}>定时任务</h2>
        <button onClick={() => openEditor({ draft: { ...emptyDraft(), project_id: project.id } })}
                disabled={atLimit} title={atLimit ? `最多 ${limits?.max_tasks} 个定时任务` : undefined}
                className="btn-line btn-sm">
          <PlusIcon className="w-3 h-3" />新建
        </button>
      </div>
      <p className="text-xs text-ink3 leading-relaxed mb-3">
        按计划在后台运行，生成的对话放进本项目，每次都带上项目指令和资料。
      </p>
      {!loaded ? (
        <div className="h-10 rounded-xl bg-wash animate-pulse" />
      ) : mine.length === 0 ? (
        <p className="py-4 text-center text-xs text-ink3">本项目还没有定时任务</p>
      ) : (
        <ul className="-mx-1 space-y-0.5">
          {mine.map(t => (
            <li key={t.id}>
              <button onClick={() => navigate(`/tasks/${t.id}`)}
                      className="w-full flex items-center gap-2.5 px-3 py-2 rounded-xl text-left hover:bg-wash transition-colors">
                <CalendarClockIcon className={`w-4 h-4 flex-shrink-0 ${t.enabled ? 'text-accent' : 'text-ink4'}`} />
                <span className="flex-1 min-w-0">
                  <span className="flex items-center gap-1.5 min-w-0">
                    <span className="truncate text-[13px] text-ink">{t.name}</span>
                    <TaskStateBadges task={t} />
                  </span>
                  <span className="block text-xs text-ink3 truncate">
                    {describeSchedule(t.schedule)}
                    {t.enabled && t.next_run_at && <> · 下次 {formatFireTime(t.next_run_at)}</>}
                  </span>
                </span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

// ── 对话 (+ 项目内搜索) ─────────────────────────────────────────────────────

function ConversationRow({ conv, onOpen }: { conv: Conversation; onOpen: () => void }) {
  return (
    <li>
      <button onClick={onOpen}
              className="w-full flex items-center gap-2 px-3 py-2 rounded-xl text-left hover:bg-wash transition-colors">
        {conv.running ? (
          <LoaderIcon className="w-3 h-3 flex-shrink-0 text-accent animate-spin-slow" />
        ) : conv.unread ? (
          <span className={`w-2 h-2 flex-shrink-0 rounded-full ${conv.unread === 'failed' ? 'bg-bad' : 'bg-accent'}`}
                aria-label={conv.unread === 'failed' ? '运行失败，尚未查看' : '有新结果，尚未查看'} role="status" />
        ) : (
          <span className="w-2 h-2 flex-shrink-0" />
        )}
        <span className={`flex-1 truncate text-[13px] ${conv.unread ? 'font-semibold text-ink' : 'text-ink2'}`}>
          {conv.title || '新对话'}
        </span>
        {/* The project page is the project's full record — archived ones included. */}
        {conv.archived && (
          <span className="flex-shrink-0 flex items-center gap-0.5 px-1 rounded text-xs text-ink3 bg-wash" title="已归档">
            <ArchiveIcon className="w-2.5 h-2.5" />已归档
          </span>
        )}
        <span className="flex-shrink-0 text-xs text-ink3 num">{formatShareTime(conv.updated_at)}</span>
      </button>
    </li>
  );
}

export function ConversationsCard({ project, convs }: { project: Project; convs: Conversation[] }) {
  const navigate = useNavigate();
  const [query, setQuery] = useState('');
  const q = query.trim();
  const search = useConversationSearch(query, project.id);
  const searching = q.length >= SEARCH_MIN_CHARS;
  // Titles filter locally at once; the server's hits replace them once they
  // are for the query on screen.
  const settled = search.query === q;
  const titleHits = useMemo(
    () => (q ? convs.filter(c => (c.title || '').toLowerCase().includes(q.toLowerCase())) : convs),
    [convs, q]);
  const open = (id: string, turn?: number) => navigate(`/chat/${id}`, { state: turn != null ? { jumpTurn: turn } : null });

  return (
    <section className={`${card} pt-6 pb-9`}>
      <div className="flex items-center justify-between gap-3 mb-2">
        <h2 className={sectionTitle}>对话</h2>
        {convs.length > 0 && (
          <label className="relative flex-1 max-w-[240px]">
            <SearchIcon className="absolute left-2.5 top-1/2 -translate-y-1/2 w-3.5 h-3.5 text-ink3 pointer-events-none" />
            <input value={query} onChange={e => setQuery(e.target.value)}
                   onKeyDown={e => { if (e.key === 'Escape') setQuery(''); }}
                   placeholder="搜索本项目的对话" aria-label="搜索本项目的对话"
                   className="w-full pl-8 pr-7 py-1.5 text-xs rounded-lg border border-line bg-page outline-none focus:border-ink3 text-ink placeholder:text-ink3" />
            {query && (
              <button onClick={() => setQuery('')} aria-label="清除搜索"
                      className="absolute right-1.5 top-1/2 -translate-y-1/2 w-5 h-5 flex items-center justify-center rounded text-ink3 hover:text-ink2">
                <XIcon className="w-3 h-3" />
              </button>
            )}
          </label>
        )}
      </div>
      {convs.length === 0 ? (
        <p className="py-6 text-center text-xs text-ink3">
          还没有对话。点「在项目中新对话」开始，或在对话列表的 ⋯ 菜单里「移到项目」。
        </p>
      ) : searching && settled ? (
        search.error ? (
          <p className="py-4 text-center text-xs text-bad">搜索失败，请稍后重试</p>
        ) : search.results.length === 0 ? (
          <p className="py-4 text-center text-xs text-ink3">本项目中没有找到「{q}」</p>
        ) : (
          <ul className="-mx-1 space-y-0.5" aria-label="搜索结果">
            {search.results.map(r => (
              <li key={r.conversation_id}>
                <button onClick={() => open(r.conversation_id, r.hits[0]?.turn)}
                        className="w-full px-3 py-2 rounded-xl text-left hover:bg-wash transition-colors">
                  <div className="truncate text-[13px] text-ink">
                    <Highlight text={r.title || '新对话'} q={r.title_hit ? q : ''} />
                  </div>
                  {r.hits.map((h, i) => (
                    <div key={i} onClick={e => { e.stopPropagation(); open(r.conversation_id, h.turn); }}
                         className="mt-1 flex items-start gap-1.5 text-xs leading-relaxed text-ink2 hover:text-ink">
                      <span className={`flex-shrink-0 mt-px px-1 rounded text-xs font-semibold ${
                        'text-ink3'}`}>
                        {h.role === 'user' ? '问' : '答'}
                      </span>
                      <span className="line-clamp-2 break-all"><Highlight text={h.snippet} q={q} /></span>
                    </div>
                  ))}
                </button>
              </li>
            ))}
          </ul>
        )
      ) : (
        <>
          {searching && (
            <div className="px-3 mb-1 flex items-center gap-1.5 text-xs text-ink3">
              <LoaderIcon className="w-3 h-3 animate-spin-slow" />正在搜索内容…
            </div>
          )}
          {titleHits.length === 0 && !searching ? (
            <p className="py-4 text-center text-xs text-ink3">没有标题包含「{q}」的对话</p>
          ) : (
            <ul className="-mx-1 space-y-0.5">
              {titleHits.map(c => <ConversationRow key={c.id} conv={c} onOpen={() => open(c.id)} />)}
            </ul>
          )}
        </>
      )}
    </section>
  );
}
