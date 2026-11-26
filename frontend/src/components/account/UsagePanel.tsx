import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { api } from '../../store/taskStore';
import { formatTokens } from '../../types';
import {
  formatMinutes, formatRate, sortSources, sourceLabel, unattendedShare, type SourceRow,
} from '../../utils/usage';
import { card, sectionTitle } from '../projects/ProjectSections';
import UsageChart, { type UsageDay } from './UsageChart';

interface UsageReport {
  summary: { today: number; month: number; total: number; turns: number };
  daily: UsageDay[];
  range_total: number;
  cache_hit_rate: number | null;
  top_conversations: { id: string; title: string | null; total_tokens: number; exists_now: number }[];
  top_tasks: { id: string; name: string | null; total_tokens: number; turns: number }[];
  // javis.md §P3.29: spend per origin and the costliest dra-task tasks.
  // Optional: an older backend has neither.
  by_source?: SourceRow[];
  top_javis_tasks?: {
    id: string; title: string | null; turns: number; total_tokens: number;
    sandbox_seconds: number; desktop_seconds: number; exists_now: number;
  }[];
}

const RANGES = [7, 30, 90];

function Tile({ label, value, hint }: { label: string; value: number; hint?: string }) {
  return (
    <div className="min-w-0">
      <div className="text-[13px] text-ink3">{label}</div>
      <div className="mt-1 text-[26px] md:text-[32px] leading-none font-semibold tracking-tight num text-ink" title={value.toLocaleString()}>
        {formatTokens(value)}
      </div>
      {hint && <div className="mt-1.5 text-xs text-ink3 num">{hint}</div>}
    </div>
  );
}

function RankRow({ to, label, muted, value, max, hint }: {
  to?: string; label: string; muted?: boolean; value: number; max: number; hint?: string;
}) {
  const name = muted
    ? <span className="truncate text-ink3">{label}</span>
    : <span className="truncate text-ink">{label}</span>;
  return (
    <li>
      <div className="flex items-baseline justify-between gap-3 text-[13px]">
        {to ? <Link to={to} title={label} className="min-w-0 flex truncate hover:underline">{name}</Link>
            : <span className="min-w-0 flex truncate">{name}</span>}
        <span className="flex-shrink-0 num text-ink2">
          {hint && <span className="mr-2 text-ink3">{hint}</span>}
          {formatTokens(value)}
        </span>
      </div>
      <div className="mt-1.5 h-[3px] rounded-full bg-wash">
        <div className="h-full rounded-full bg-ink3" style={{ width: `${Math.max(2, (value / max) * 100)}%` }} />
      </div>
    </li>
  );
}

/** Spend per origin: the owner's own turns, then the work nobody watched. */
function BySource({ rows, days }: { rows: SourceRow[]; days: number }) {
  const share = unattendedShare(rows);
  const anyDesktop = rows.some(r => r.desktop_seconds > 0);
  const anySandbox = rows.some(r => r.sandbox_seconds > 0);
  const th = 'pr-2 py-2 font-normal text-right first:text-left';
  const td = 'pr-2 py-2 text-right num first:text-left';
  return (
    <section className={`${card} pt-6 pb-9 space-y-3 min-w-0`}>
      <div className="min-w-0">
        <h2 className={sectionTitle}>按来源</h2>
        <p className="mt-1 text-[13px] text-ink2 num">
          近 {days} 天，Javis 在没人看着时花掉的占 {formatRate(share)}（主线事件轮、后台任务、定时任务）
        </p>
      </div>
      <div className="overflow-x-auto">
        <table className="w-full text-[13px]">
          <thead className="text-ink3">
            <tr>
              <th className={th}>来源</th>
              <th className={th}>轮次</th>
              <th className={th}>token</th>
              <th className={th}>今日</th>
              {anySandbox && <th className={th} title="e2b 代码沙箱的运行时长；本机 docker 不计">沙箱</th>}
              {anyDesktop && <th className={th} title="e2b 桌面的运行时长；暂停中不计">桌面</th>}
            </tr>
          </thead>
          <tbody className="text-ink">
            {sortSources(rows).map(r => {
              const [label, hint] = sourceLabel(r.source);
              return (
                <tr key={r.source ?? 'none'} className="border-t border-line">
                  <td className={td} title={hint}>
                    <span className={r.source ? '' : 'text-ink3'}>{label}</span>
                  </td>
                  <td className={td}>{r.turns.toLocaleString()}</td>
                  <td className={td} title={r.total_tokens.toLocaleString()}>{formatTokens(r.total_tokens)}</td>
                  <td className={td}>{r.today_tokens ? formatTokens(r.today_tokens) : '—'}</td>
                  {anySandbox && <td className={td}>{formatMinutes(r.sandbox_seconds)}</td>}
                  {anyDesktop && <td className={td}>{formatMinutes(r.desktop_seconds)}</td>}
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </section>
  );
}

/** The caller's own token usage. Figures come from the usage ledger, so they
    include failed and stopped turns and don't shrink when a conversation is
    deleted. */
export default function UsagePanel() {
  const [days, setDays] = useState(30);
  const [report, setReport] = useState<UsageReport | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let stale = false;
    setLoading(true);
    const tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
    api<UsageReport>(`/usage?days=${days}&tz=${encodeURIComponent(tz)}`)
      .then(r => { if (!stale) { setReport(r); setError(null); } })
      .catch(err => { if (!stale) setError(err instanceof Error ? err.message : '加载用量失败'); })
      .finally(() => { if (!stale) setLoading(false); });
    return () => { stale = true; };
  }, [days]);

  if (!report) {
    return error
      ? <p className="text-xs text-bad">{error}</p>
      : <p className="text-xs text-ink3">加载中…</p>;
  }

  const { summary, top_conversations: convs, top_tasks: tasks } = report;
  const sources = report.by_source ?? [];
  const jtasks = report.top_javis_tasks ?? [];
  return (
    <div>
      {error && <p className="text-xs text-bad">{error}</p>}
      <div className="grid grid-cols-3 gap-6 pb-8">
        <Tile label="今日" value={summary.today} />
        <Tile label="本月" value={summary.month} />
        <Tile label="累计" value={summary.total} hint={`${summary.turns.toLocaleString()} 轮`} />
      </div>

      <section className={`${card} pt-6 pb-9 space-y-3 ${loading ? 'opacity-70' : ''} transition-opacity`}>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="min-w-0">
            <h2 className={sectionTitle}>每日 token 用量</h2>
            <p className="mt-1 text-[13px] text-ink2 num">
              {/* From the loaded report: while a new range loads, `days` is ahead of the data on screen. */}
              近 {report.daily.length} 天共 {formatTokens(report.range_total)}，缓存命中 {formatRate(report.cache_hit_rate)}
            </p>
          </div>
          <div role="radiogroup" aria-label="时间范围" className="seg">
            {RANGES.map(r => (
              <button key={r} role="radio" aria-checked={days === r} aria-selected={days === r} onClick={() => setDays(r)} className="num">{r} 天</button>
            ))}
          </div>
        </div>
        <UsageChart daily={report.daily} />
      </section>

      {sources.length > 0 && <BySource rows={sources} days={report.daily.length} />}

      {(convs.length > 0 || tasks.length > 0 || jtasks.length > 0) && (
        <div className={`grid gap-x-10 ${tasks.length > 0 || jtasks.length > 0 ? 'md:grid-cols-2' : ''}`}>
          {convs.length > 0 && (
            <section className={`${card} pt-6 pb-9 space-y-3 min-w-0`}>
              <h2 className={sectionTitle}>消耗最多的对话</h2>
              <ul className="space-y-2.5">
                {convs.map(c => (
                  <RankRow key={c.id} to={c.exists_now ? `/chat/${c.id}` : undefined}
                           label={c.exists_now ? c.title || '新对话' : '已删除的对话'} muted={!c.exists_now}
                           value={c.total_tokens} max={convs[0].total_tokens} />
                ))}
              </ul>
            </section>
          )}
          {tasks.length > 0 && (
            <section className={`${card} pt-6 pb-9 space-y-3 min-w-0`}>
              <h2 className={sectionTitle}>消耗最多的定时任务</h2>
              <ul className="space-y-2.5">
                {tasks.map(t => (
                  <RankRow key={t.id} to={t.name != null ? `/tasks/${t.id}` : undefined}
                           label={t.name ?? '已删除的任务'} muted={t.name == null}
                           value={t.total_tokens} max={tasks[0].total_tokens} hint={`${t.turns} 次`} />
                ))}
              </ul>
            </section>
          )}
          {jtasks.length > 0 && (
            <section className={`${card} pt-6 pb-9 space-y-3 min-w-0`}>
              <h2 className={sectionTitle}>消耗最多的后台任务</h2>
              <ul className="space-y-2.5">
                {jtasks.map(t => {
                  const minutes = t.sandbox_seconds + t.desktop_seconds;
                  return (
                    <RankRow key={t.id} to={t.exists_now ? `/chat/${t.id}` : undefined}
                             label={t.exists_now ? t.title || '任务' : '已删除的任务'} muted={!t.exists_now}
                             value={t.total_tokens} max={jtasks[0].total_tokens}
                             hint={`${t.turns} 轮${minutes > 0 ? ` · ${formatMinutes(minutes)}` : ''}`} />
                  );
                })}
              </ul>
            </section>
          )}
        </div>
      )}

      <p className="border-t border-line pt-6 text-xs leading-relaxed text-ink3 max-w-[72ch]">
        统计每轮对话的全部模型调用，包括子代理、上下文压缩和定时任务。失败和手动停止的轮次同样计入，删除对话不会减少用量；
        停止时仍在运行的子代理，其消耗可能统计不到。沙箱和桌面时长只计 e2b 计费的运行时间（本机 docker 和暂停中的不计）。
      </p>
    </div>
  );
}
