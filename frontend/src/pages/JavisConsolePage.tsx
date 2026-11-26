/**
 * Javis 后台 (/javis, javis.md §P3.14): what Javis does and keeps an eye on
 * in the background, in one place, with the owner's controls.
 *
 * - 任务: every dra-task, newest first, by status and by search (§P3.40); each opens its own
 *   conversation (the task's full record); a live one can be stopped (the
 *   main line hears of it).
 * - 盯梢: every dra-watch — what, when it fires, the last value and check,
 *   errors — with 暂停 / 恢复 / 删除. Javis sees the change in its next turn.
 * - 跟进: follow-ups Javis set for itself (dra-later), with 取消.
 * - 通知: every notice Javis sent, with the owner's rating and note
 *   (javis.md §P3.24) and the last 30 days in one line — the flywheel's data.
 * - Above the notices: whether this browser gets notices with no tab open
 *   (Web Push, §P3.23), with 开启.
 *
 * Owner only: for anyone else the endpoints answer 404 and the page says so.
 * It re-reads on a `javis` live event and every POLL_MS while a task runs.
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { useChatStore } from '../store/chatStore';
import { api } from '../store/taskStore';
import { onLiveEvent } from '../store/liveEvents';
import { useJavisStore, type JavisNotice, type JavisTask, type JavisTaskHit, type NoticeStats } from '../store/javisStore';
import JavisNoticeRating from '../components/javis/JavisNoticeRating';
import JavisFileChips from '../components/javis/JavisFiles';
import { formatDuration, formatFireTime, formatRelative } from '../utils/schedule';
import { TASK_STATUS_LABEL, TaskStatusIcon, isLive, taskTone } from '../components/javis/JavisTasks';
import PageHeader, { Page, Tabs } from '../components/shell/PageHeader';
import { clock, dayLabel } from '../utils/day';
import { plainText } from '../utils/plainText';
import { useNow } from '../hooks/useNow';
import Highlight from '../components/markdown/Highlight';
import { AlertTriangleIcon, SearchIcon, XIcon } from '../components/icons';

const POLL_MS = 20_000;
const PAGE = 30;
const PAGE_MAX = 100;         // the endpoint's own limit
const SEARCH_DELAY_MS = 250;

export interface JavisWatch {
  id: string;
  kind: string;
  url: string;
  note: string;
  status: 'active' | 'paused' | 'done';
  once: number | boolean;
  interval_seconds: number;
  condition: string;
  last_value: string | null;
  last_checked_at: string | null;
  next_check_at: string | null;
  last_error: string | null;
  errors: number;
  triggers: number;
  last_triggered_at: string | null;
  created_at: string;
}

export interface JavisFollowup { id: string; note: string; due: string | null; created_at: string | null }

type Tab = 'tasks' | 'watches' | 'followups' | 'notices';
type TaskFilter = '' | 'live' | 'done' | 'failed' | 'cancelled';

const FILTERS: [TaskFilter, string][] = [['', '全部'], ['live', '进行中'], ['done', '已完成'], ['failed', '失败'], ['cancelled', '已停止']];

function secondsBetween(a: string | null, b: string | null): number | null {
  if (!a) return null;
  const end = b ? Date.parse(b) : Date.now();
  const start = Date.parse(a);
  return Number.isFinite(start) && Number.isFinite(end) ? Math.max(0, Math.round((end - start) / 1000)) : null;
}

/** Two-click confirm inline (no browser dialog). */
function ConfirmButton({ label, confirm, onConfirm, danger }: {
  label: string; confirm: string; onConfirm: () => Promise<void> | void; danger?: boolean;
}) {
  const [armed, setArmed] = useState(false);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    if (!armed) return;
    const t = setTimeout(() => setArmed(false), 4000);
    return () => clearTimeout(t);
  }, [armed]);
  return (
    <button
      disabled={busy}
      onClick={async e => {
        e.preventDefault();
        if (!armed) { setArmed(true); return; }
        setBusy(true);
        try { await onConfirm(); } finally { setBusy(false); setArmed(false); }
      }}
      className={`btn-quiet btn-sm ${armed ? 'text-bad hover:text-bad' : danger ? 'hover:text-bad' : ''}`}
    >
      {armed ? confirm : label}
    </button>
  );
}

function SmallButton({ children, onClick }: { children: React.ReactNode; onClick: () => Promise<void> | void }) {
  const [busy, setBusy] = useState(false);
  return (
    <button disabled={busy}
            onClick={async () => { setBusy(true); try { await onClick(); } finally { setBusy(false); } }}
            className="btn-quiet btn-sm">
      {children}
    </button>
  );
}

const ROW = 'group py-4';

const HIT_LABEL: Record<JavisTaskHit['where'], string> = {
  file: '文件', brief: '说明', question: '问', answer: '答', summary: '摘要', error: '原因',
};

/** Where a searched task has the words; a message opens at its turn. */
function TaskHit({ t, q }: { t: JavisTask; q: string }) {
  const hit = t.hit!;
  const body = (
    <>
      <span className="flex-shrink-0 text-ink3">{HIT_LABEL[hit.where]}</span>
      <span className="line-clamp-2 break-all"><Highlight text={hit.text} q={q} />{!!hit.more && ` 等 ${hit.more + 1} 个文件`}</span>
    </>
  );
  const cls = 'mt-1 flex items-start gap-2 text-[13px] leading-relaxed text-ink2';
  return t.conversation_id && hit.turn != null
    ? <Link to={`/chat/${t.conversation_id}`} state={{ jumpTurn: hit.turn }} data-testid="javis-task-hit"
            className={`${cls} hover:text-ink`}>{body}</Link>
    : <div className={cls} data-testid="javis-task-hit">{body}</div>;
}

function TasksTab({ onError }: { onError: (m: string) => void }) {
  // ?status= picks the first filter (the main line's status bar links to 进行中).
  // The search and the filter stay in the address, so that coming back from a
  // task finds the list as it was.
  const [params, setParams] = useSearchParams();
  const [filter, setFilter] = useState<TaskFilter>(
    () => (FILTERS.find(([k]) => k && k === params.get('status'))?.[0] ?? '') as TaskFilter);
  const [tasks, setTasks] = useState<JavisTask[]>([]);
  const [total, setTotal] = useState(0);
  const [counts, setCounts] = useState<Record<string, number>>({});
  const [loaded, setLoaded] = useState(false);
  const [input, setInput] = useState(() => params.get('q') ?? '');
  const [q, setQ] = useState(() => (params.get('q') ?? '').trim());
  useEffect(() => {
    const t = setTimeout(() => setQ(input.trim()), input.trim() ? SEARCH_DELAY_MS : 0);
    return () => clearTimeout(t);
  }, [input]);
  useEffect(() => {
    setParams(prev => {
      const next = new URLSearchParams(prev);
      if (q) next.set('q', q); else next.delete('q');
      if (filter) next.set('status', filter); else next.delete('status');
      return next;
    }, { replace: true });
  }, [q, filter]); // eslint-disable-line react-hooks/exhaustive-deps
  // … and a link to this page (the status bar's 进行中, the sidebar's 后台)
  // clicked while it is open sets them.
  useEffect(() => {
    const urlQ = (params.get('q') ?? '').trim();
    const urlFilter = (FILTERS.find(([k]) => k && k === params.get('status'))?.[0] ?? '') as TaskFilter;
    if (urlQ !== q) { setQ(urlQ); setInput(urlQ); }
    if (urlFilter !== filter) setFilter(urlFilter);
  }, [params]); // eslint-disable-line react-hooks/exhaustive-deps

  // A slow answer for an earlier search or filter must not replace a newer one.
  const shown = useRef('');
  shown.current = `${filter}|${q}`;
  const load = useCallback(async (more = false) => {
    const mine = `${filter}|${q}`;
    try {
      const offset = more ? tasks.length : 0;
      // A refresh re-reads everything shown, so loaded pages stay.
      const limit = more ? PAGE : Math.min(PAGE_MAX, Math.max(PAGE, tasks.length));
      const r = await api<{ tasks: JavisTask[]; total: number; counts: Record<string, number> }>(
        `/javis/tasks?view=all&limit=${limit}&offset=${offset}${filter ? `&status=${filter}` : ''}`
        + (q ? `&q=${encodeURIComponent(q)}` : ''));
      if (mine !== shown.current) return;
      setTasks(t => (more ? [...t, ...r.tasks] : r.tasks));
      setTotal(r.total);
      setCounts(r.counts);
      setLoaded(true);
    } catch (e) {
      onError(e instanceof Error ? e.message : String(e));
    }
  }, [filter, q, tasks.length, onError]);

  useEffect(() => { setLoaded(false); load(false); }, [filter, q]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => onLiveEvent(e => { if (e.type === 'javis' || e.type === 'hello' || e.type === 'resync') load(false); }), [load]);
  const anyLive = tasks.some(isLive);
  useEffect(() => {
    if (!anyLive) return;
    const t = setInterval(() => load(false), POLL_MS);
    return () => clearInterval(t);
  }, [anyLive, load]);

  const now = useNow(60_000);
  const all = Object.values(counts).reduce((a, b) => a + b, 0);
  return (
    <div>
      <div className="flex flex-wrap items-center gap-3 mb-2">
        <div className="seg max-w-full overflow-x-auto [scrollbar-width:none]" role="tablist" aria-label="任务状态">
          {FILTERS.map(([key, label]) => {
            const n = key ? counts[key] ?? 0 : all;
            return (
              <button key={key || 'all'} role="tab" aria-selected={filter === key} onClick={() => setFilter(key)}>
                {label}<span className="num text-ink3">{n}</span>
              </button>
            );
          })}
        </div>
        <label className="relative flex-1 min-w-[220px]">
          <SearchIcon className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-ink4 pointer-events-none" />
          <input value={input} onChange={e => setInput(e.target.value)} maxLength={100}
                 onKeyDown={e => { if (e.key === 'Escape' && !e.nativeEvent.isComposing) setInput(''); }}
                 placeholder="搜标题、说明、问答、结果文件名" aria-label="搜索任务"
                 className="field h-8 py-0 pl-9 pr-8 text-[13px]" />
          {input && (
            <button onClick={() => setInput('')} aria-label="清除搜索" className="absolute right-2.5 top-1/2 -translate-y-1/2 text-ink3 hover:text-ink">
              <XIcon className="w-3.5 h-3.5" />
            </button>
          )}
        </label>
      </div>
      {loaded && !tasks.length && (
        <p className="py-12 text-[15px] text-ink2 max-w-[52ch] leading-relaxed">
          {q ? `${filter ? '这一类里' : ''}没有包含「${q}」的任务。` : filter ? '没有这一类的任务。' : '还没有任务。在主线里交代一件需要调研或要出交付物的事，Javis 会把它开成任务。'}
        </p>
      )}
      <ul>
        {tasks.map((t, i) => {
          const dur = secondsBetween(t.started_at, t.status === 'running' ? null : t.finished_at);
          const text = plainText(t.error && t.status !== 'done' ? t.error : t.summary, 220);
          const at = Date.parse(t.created_at);   // the list's own order
          const day = dayLabel(at, now);
          const head = i === 0 || dayLabel(Date.parse(tasks[i - 1].created_at), now) !== day ? day : null;
          const ended = !isLive(t);
          return (
            <li key={t.id}>
              {head && <div className="pt-7 pb-2 text-[13px] text-ink3 border-b border-line">{head}</div>}
              <div className="group flex gap-4 md:gap-5 py-4 border-b border-line" data-testid="javis-task-row">
                <span className="w-11 flex-shrink-0 text-[13px] leading-6 text-ink3 num" title={t.finished_at ? `${clock(at)} 交代，${dayLabel(Date.parse(t.finished_at), now)} ${clock(Date.parse(t.finished_at))} 结束` : undefined}>{clock(at)}</span>
                <TaskStatusIcon status={t.status} className="w-[15px] h-[15px] mt-[5px] flex-shrink-0" />
                <div className="flex-1 min-w-0">
                  <div className="flex items-baseline flex-wrap gap-x-2.5">
                    {t.conversation_id ? (
                      <Link to={`/chat/${t.conversation_id}`} className="text-[15px] leading-6 font-medium text-ink hover:underline decoration-line2 underline-offset-4">
                        <Highlight text={t.title} q={q} />
                      </Link>
                    ) : <span className="text-[15px] leading-6 font-medium"><Highlight text={t.title} q={q} /></span>}
                    {t.waiting && <span className="text-xs font-medium text-warn" title={t.waiting}>等你</span>}
                    {ended && !t.seen && (t.status === 'done'
                      ? <span className="text-xs font-medium text-ok" title="还没打开看过">新结果</span>
                      : <span className="text-xs font-medium text-ink2" title="还没打开看过">未看</span>)}
                  </div>
                  {q && t.hit ? <TaskHit t={t} q={q} /> : text && (
                    <p className={`mt-0.5 text-[13px] leading-relaxed line-clamp-2 max-w-[80ch] ${t.error && t.status !== 'done' ? 'text-bad' : 'text-ink2'}`}>{text}</p>
                  )}
                  {ended && t.conversation_id && t.files.length > 0 && (
                    <JavisFileChips className="mt-2" files={t.files.slice(0, 4).map(p => ({ conversation_id: t.conversation_id!, path: p, name: p.slice(p.lastIndexOf('/') + 1) }))} />
                  )}
                </div>
                <div className="flex-shrink-0 text-right text-xs leading-6 text-ink3 num">
                  <div>
                    <span className={t.status === 'done' ? '' : taskTone(t.status)}>{t.status === 'done' ? '' : TASK_STATUS_LABEL[t.status]}</span>
                    {dur != null && <span className="hidden sm:inline">{t.status === 'done' ? '' : ' · '}{formatDuration(dur)}</span>}
                  </div>
                  {(isLive(t) || !t.full_access) && <div className="flex items-center justify-end gap-1 h-6">
                    {isLive(t) && (
                      <span className="last:-mr-2.5 md:opacity-0 md:group-hover:opacity-100 focus-within:opacity-100 transition-opacity">
                        <ConfirmButton label="停止" confirm="确认停止？" danger
                                       onConfirm={async () => {
                                         try { await api(`/javis/tasks/${t.id}/cancel`, { method: 'POST' }); await load(false); }
                                         catch (e) { onError(e instanceof Error ? e.message : String(e)); }
                                       }} />
                      </span>
                    )}
                    {!t.full_access && <span title="这个任务由事件触发，连接器只能读">只读</span>}
                  </div>}
                </div>
              </div>
            </li>
          );
        })}
      </ul>
      {tasks.length < total && (
        <div className="mt-5">
          <SmallButton onClick={() => load(true)}>再看 {Math.min(PAGE, total - tasks.length)} 个（还有 {total - tasks.length}）</SmallButton>
        </div>
      )}
    </div>
  );
}

const WATCH_STATUS: Record<JavisWatch['status'], [string, string]> = {
  active: ['盯着', 'text-accent'],
  paused: ['已暂停', 'text-warn'],
  done: ['已完成', 'text-ink3'],
};

function every(seconds: number): string {
  if (seconds % 86400 === 0) return `${seconds / 86400} 天`;
  if (seconds % 3600 === 0) return `${seconds / 3600} 小时`;
  return `${Math.round(seconds / 60)} 分钟`;
}

function WatchesTab({ onError }: { onError: (m: string) => void }) {
  const [watches, setWatches] = useState<JavisWatch[] | null>(null);
  const load = useCallback(async () => {
    try { setWatches((await api<{ watches: JavisWatch[] }>('/javis/watches')).watches); }
    catch (e) { onError(e instanceof Error ? e.message : String(e)); }
  }, [onError]);
  useEffect(() => { load(); }, [load]);
  useEffect(() => onLiveEvent(e => { if (e.type === 'javis' || e.type === 'hello' || e.type === 'resync') load(); }), [load]);
  const act = async (id: string, action: 'pause' | 'resume' | 'delete') => {
    try {
      await api(action === 'delete' ? `/javis/watches/${id}` : `/javis/watches/${id}/${action}`,
                { method: action === 'delete' ? 'DELETE' : 'POST' });
      await load();
    } catch (e) { onError(e instanceof Error ? e.message : String(e)); }
  };
  if (watches && !watches.length) {
    return <p className="py-12 text-[15px] text-ink2 max-w-[52ch] leading-relaxed">没有盯梢。对 Javis 说"帮我盯着 X，变化了告诉我"，它会设一个。</p>;
  }
  return (
    <ul className="divide-y divide-line">
      {(watches || []).map(w => {
        const [label, cls] = WATCH_STATUS[w.status] ?? [w.status, ''];
        return (
          <li key={w.id} className={`${ROW} flex gap-6`} data-testid="javis-watch-row">
            <div className="w-[92px] flex-shrink-0">
              <div className="text-[22px] leading-7 font-medium tracking-tight num truncate" title={w.last_value ?? undefined}>{w.last_value || '—'}</div>
              <div className={`text-xs ${cls}`}>{label}</div>
            </div>
            <div className="flex-1 min-w-0">
              <p className="text-[15px] leading-6 text-ink line-clamp-2" title={w.note}>{plainText(w.note, 180)}</p>
              <p className="mt-1 text-xs text-ink3 num">
                {w.condition} 时触发 · 每 {every(w.interval_seconds)}看一次{w.once ? ' · 只触发一次' : ''} · 已触发 {w.triggers} 次
                {w.last_checked_at && <> · {formatRelative(w.last_checked_at)}看过</>}
                {w.status === 'active' && w.next_check_at && <> · 下次 {formatFireTime(w.next_check_at)}</>}
              </p>
              <a href={w.url} target="_blank" rel="noopener noreferrer" className="mt-0.5 block text-xs text-ink3 truncate hover:text-ink hover:underline">{w.url}</a>
              {w.last_error && (
                <p className="mt-1 flex items-start gap-1 text-xs text-bad">
                  <AlertTriangleIcon className="w-3.5 h-3.5 flex-shrink-0 mt-px" />
                  <span className="break-words">最近出错{w.errors ? `（连续 ${w.errors} 次）` : ''}：{w.last_error}</span>
                </p>
              )}
            </div>
            <span className="flex items-start gap-0.5 flex-shrink-0 md:opacity-0 md:group-hover:opacity-100 focus-within:opacity-100 transition-opacity">
              {w.status === 'active' && <SmallButton onClick={() => act(w.id, 'pause')}>暂停</SmallButton>}
              {w.status !== 'active' && <SmallButton onClick={() => act(w.id, 'resume')}>恢复</SmallButton>}
              <ConfirmButton label="删除" confirm="确认删除？" onConfirm={() => act(w.id, 'delete')} />
            </span>
          </li>
        );
      })}
    </ul>
  );
}

function FollowupsTab({ onError }: { onError: (m: string) => void }) {
  const [items, setItems] = useState<JavisFollowup[] | null>(null);
  const load = useCallback(async () => {
    try { setItems((await api<{ followups: JavisFollowup[] }>('/javis/followups')).followups); }
    catch (e) { onError(e instanceof Error ? e.message : String(e)); }
  }, [onError]);
  useEffect(() => { load(); }, [load]);
  useEffect(() => onLiveEvent(e => { if (e.type === 'javis' || e.type === 'hello' || e.type === 'resync') load(); }), [load]);
  if (items && !items.length) {
    return <p className="py-12 text-[15px] text-ink2 max-w-[52ch] leading-relaxed">没有待办的跟进。Javis 答应"晚点提醒你 / 回头再看"时，会在这里留一条。</p>;
  }
  return (
    <ul className="divide-y divide-line">
      {(items || []).map(f => (
        <li key={f.id} className={`${ROW} flex gap-6`} data-testid="javis-followup-row">
          <div className="w-[92px] flex-shrink-0">
            <div className="text-[22px] leading-7 font-medium tracking-tight num">{f.due ? clock(Date.parse(f.due)) : '—'}</div>
            <div className="text-xs text-ink3">{f.due ? dayLabel(Date.parse(f.due), Date.now()) : '时间未定'}</div>
          </div>
          <p className="flex-1 min-w-0 text-sm leading-relaxed text-ink2 whitespace-pre-wrap break-words line-clamp-6 hover:line-clamp-none">{f.note}</p>
          <span className="flex-shrink-0 md:opacity-0 md:group-hover:opacity-100 focus-within:opacity-100 transition-opacity">
            <ConfirmButton label="取消" confirm="确认取消？" onConfirm={async () => {
              try { await api(`/javis/followups/${f.id}`, { method: 'DELETE' }); await load(); }
              catch (e) { onError(e instanceof Error ? e.message : String(e)); }
            }} />
          </span>
        </li>
      ))}
    </ul>
  );
}

/** Whether this browser gets Javis's notices with no tab open (Web Push,
    javis.md §P3.23), and the one control for it. */
function PushLine() {
  const push = useJavisStore(s => s.push);
  const mainlineId = useJavisStore(s => s.mainlineId);
  useEffect(() => { if (mainlineId) useJavisStore.getState().syncPush(); }, [mainlineId]);
  if (!push || push === 'disabled') return null;
  const text: Record<Exclude<typeof push, 'disabled'>, string> = {
    on: '这个浏览器已开启系统通知：关掉标签页也能收到 Javis 的通知。',
    off: '这个浏览器还没开启系统通知：只有开着 Javis 页面时才看得到通知。',
    denied: '浏览器拒绝了 Javis 的通知：请在浏览器的网站设置里允许通知，再刷新本页。',
    unsupported: '这个浏览器不支持推送通知（需要 HTTPS 或本机地址；iPhone 上要先把 Javis 添加到主屏幕）。',
    error: '系统通知没能开启（推送服务连不上？），稍后刷新再试。',
  };
  return (
    <p className="mb-5 text-[13px] text-ink2" data-testid="javis-push-line">
      {text[push]}
      {(push === 'off' || push === 'error') && (
        <button onClick={() => useJavisStore.getState().enablePush()}
                className="ml-2 font-medium text-ink underline decoration-line2 underline-offset-[3px] hover:decoration-ink">开启</button>
      )}
    </p>
  );
}

const SOURCE_LABEL: Record<string, string> = { typed: '你问的', event: '主动', task: '任务等你' };

/** Every notice Javis sent, newest first, each with its rating (§P3.24). */
function NoticesTab({ onError }: { onError: (m: string) => void }) {
  const [items, setItems] = useState<JavisNotice[] | null>(null);
  const [stats, setStats] = useState<NoticeStats | null>(null);
  const [hasMore, setHasMore] = useState(false);
  const load = useCallback(async () => {
    try {
      const r = await api<{ notifications: JavisNotice[]; stats?: NoticeStats; has_more: boolean }>(
        `/javis/notifications?unread=false&limit=${PAGE}`);
      setItems(r.notifications);
      setStats(r.stats ?? null);
      setHasMore(r.has_more);
    } catch (e) { onError(e instanceof Error ? e.message : String(e)); }
  }, [onError]);
  const more = async () => {
    const last = items?.[items.length - 1];
    if (!last) return;
    try {
      const r = await api<{ notifications: JavisNotice[]; has_more: boolean }>(
        `/javis/notifications?unread=false&limit=${PAGE}&before_id=${last.id}`);
      setItems(prev => [...(prev || []), ...r.notifications]);
      setHasMore(r.has_more);
    } catch (e) { onError(e instanceof Error ? e.message : String(e)); }
  };
  // After a rating only the stats line is re-read: the loaded pages stay.
  const refreshStats = useCallback(async () => {
    try {
      const r = await api<{ stats?: NoticeStats }>('/javis/notifications?unread=false&limit=1');
      setStats(r.stats ?? null);
    } catch { /* the next load has them */ }
  }, []);
  useEffect(() => { load(); }, [load]);
  useEffect(() => onLiveEvent(e => { if (e.type === 'hello' || e.type === 'resync') load(); }), [load]);
  if (items && !items.length) {
    return <p className="py-12 text-[15px] text-ink2 max-w-[52ch] leading-relaxed">Javis 还没发过通知。它主动找你时（提醒到点、盯梢触发、任务完成），会在这里留一条，你可以评它值不值得打扰。</p>;
  }
  return (
    <div>
      <PushLine />
      {stats && stats.sent > 0 && (
        <p className="mb-2 text-[13px] text-ink2 num" data-testid="javis-notice-stats">
          近 30 天发出 {stats.sent} 条：有用 {stats.useful}，不必打扰 {stats.unwanted}，未评 {stats.unrated}。你的评价 Javis 下一轮会看到，并记进它的「打扰的分寸」。
        </p>
      )}
      <ul className="divide-y divide-line">
        {(items || []).map(n => {
          const at = Date.parse(n.created_at);
          return (
            <li key={n.id} className={`${ROW} flex gap-6`} data-testid="javis-notice-row">
              <div className="w-[76px] flex-shrink-0 text-xs text-ink3 num leading-6">
                <div className="text-[13px] text-ink2">{clock(at)}</div>
                <div className="leading-4">{dayLabel(at, Date.now())}</div>
                {n.source && <div className="leading-4 mt-1">{SOURCE_LABEL[n.source] ?? n.source}</div>}
              </div>
              <div className="flex-1 min-w-0">
                <p className="text-[15px] leading-relaxed text-ink whitespace-pre-wrap break-words max-w-[72ch]">{n.text}</p>
                {!!n.files?.length && <JavisFileChips className="mt-2" files={n.files} />}
                <div className="mt-2 flex flex-wrap items-center gap-3">
                  <JavisNoticeRating notice={n}
                                     onRated={r => { setItems(prev => (prev || []).map(x => (x.id === r.id ? { ...x, ...r } : x))); refreshStats(); }} />
                  {n.conversation_id && (
                    <Link to={`/chat/${n.conversation_id}`} className="ml-auto text-xs text-ink3 hover:text-ink hover:underline underline-offset-2">
                      {n.conversation_id === useJavisStore.getState().mainlineId ? '在主线' : '打开任务'}
                    </Link>
                  )}
                </div>
              </div>
            </li>
          );
        })}
      </ul>
      {hasMore && <div className="pt-4"><SmallButton onClick={more}>加载更多</SmallButton></div>}
    </div>
  );
}

const TABS: [Tab, string][] = [['tasks', '任务'], ['watches', '盯梢'], ['followups', '跟进'], ['notices', '通知']];

export default function JavisConsolePage() {
  const [params, setParams] = useSearchParams();
  const tab = (TABS.find(([k]) => k === params.get('tab'))?.[0] ?? 'tasks') as Tab;
  const [error, setError] = useState<string | null>(null);
  const onError = useCallback((m: string) => setError(m), []);
  useEffect(() => {
    useJavisStore.getState().init();
    // A preview opened beside this list belongs to it; the chat's own waits
    // and comes back with the chat.
    const chats = useChatStore.getState().previewFile;
    useChatStore.getState().closePreview();
    return () => useChatStore.setState({ previewFile: chats });
  }, []);

  return (
    <Page>
      <PageHeader title="后台" note="Javis 替你做的、盯着的、答应回头再办的。每个任务都是一段独立的对话，点开就是完整记录。">
        <Tabs tabs={TABS} value={tab} onChange={key => setParams(key === 'tasks' ? {} : { tab: key }, { replace: true })} />
      </PageHeader>
      {error && (
        <p className="mb-4 flex items-start gap-2 text-[13px] text-bad">
          <AlertTriangleIcon className="w-4 h-4 flex-shrink-0 mt-0.5" /><span className="flex-1">{error}</span>
          <button onClick={() => setError(null)} className="text-ink3 hover:text-ink">知道了</button>
        </p>
      )}
      {tab === 'tasks' && <TasksTab onError={onError} />}
      {tab === 'watches' && <WatchesTab onError={onError} />}
      {tab === 'followups' && <FollowupsTab onError={onError} />}
      {tab === 'notices' && <NoticesTab onError={onError} />}
    </Page>
  );
}
