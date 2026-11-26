/**
 * The desk: what Javis has in hand, beside the main line. Only what is
 * there — an empty section is not drawn. In the order it matters: what waits
 * on the owner, what is being done, results nobody opened, what comes next,
 * what is watched, and the last things Javis said.
 */
import { useMemo, type ReactNode } from 'react';
import { Link } from 'react-router-dom';
import { useDeskStore } from '../../store/deskStore';
import { useJavisStore, type JavisTask } from '../../store/javisStore';
import { useTaskStore } from '../../store/taskStore';
import { useNow } from '../../hooks/useNow';
import { agenda, clock, dayLabel } from '../../utils/day';
import { taskMinutes } from '../../utils/javisStatus';
import { plainText } from '../../utils/plainText';
import { isLive, TaskStatusIcon } from '../javis/JavisTasks';
import { EyeIcon } from '../icons';

const AGENDA_MAX = 7;
const NOTICES_MAX = 3;

function Section({ title, to, children }: { title: string; to?: string; children: ReactNode }) {
  return (
    <section className="mb-7">
      <h2 className="mb-2 flex items-baseline justify-between text-xs font-medium text-ink3">
        {title}
        {to && <Link to={to} className="font-normal hover:text-ink transition-colors">全部</Link>}
      </h2>
      {children}
    </section>
  );
}

const ROW = 'flex gap-2.5 -mx-2 px-2 py-1.5 rounded-lg hover:bg-wash transition-colors';

function TaskRow({ t, note }: { t: JavisTask; note: string }) {
  return (
    <Link to={t.conversation_id ? `/chat/${t.conversation_id}` : '/javis'} className={ROW} title={t.title}>
      <TaskStatusIcon status={t.status} className="w-3.5 h-3.5 mt-[3px] flex-shrink-0" />
      <span className="min-w-0 flex-1">
        <span className="block text-[13px] leading-5 text-ink line-clamp-2">{t.title}</span>
        {note && <span className="block text-xs text-ink3 num">{note}</span>}
      </span>
    </Link>
  );
}

export default function Desk() {
  const now = useNow(30_000);
  const summary = useJavisStore(s => s.summary);
  const tasks = useJavisStore(s => s.tasks);
  const scheduled = useTaskStore(s => s.tasks);
  const { followups, watches, notices } = useDeskStore();

  const asks = summary?.waiting ?? [];
  const live = tasks.filter(t => isLive(t) && !t.waiting);
  const results = tasks.filter(t => !isLive(t) && !t.seen);
  const next = useMemo(() => agenda({ scheduled, followups }, now).slice(0, AGENDA_MAX), [scheduled, followups, now]);
  const watching = watches.filter(w => w.status !== 'done');

  let lastDay = '';
  return (
    <aside className="h-full overflow-y-auto scrollbar-thin px-6 pt-6 pb-8" aria-label="案头" data-testid="desk">
      {asks.length > 0 && (
        <Section title="等你">
          <div className="space-y-2">
            {asks.map(w => (
              <Link key={`${w.conversation_id}${w.kind}`} to={`/chat/${w.conversation_id}`}
                    className="block rounded-lg bg-warn-wash px-3 py-2.5 hover:brightness-[.98] transition">
                <span className="block text-[13px] font-medium text-warn line-clamp-1">{w.task_id ? w.title : 'Javis 问你'}</span>
                <span className="block mt-0.5 text-xs text-ink2 leading-relaxed line-clamp-3">{plainText(w.prompt, 160)}</span>
              </Link>
            ))}
          </div>
        </Section>
      )}

      {live.length > 0 && (
        <Section title="在办" to="/javis?tab=tasks&status=live">
          {live.map(t => <TaskRow key={t.id} t={t} note={t.status === 'queued' ? '排队中' : `已 ${taskMinutes(t, now)}`} />)}
        </Section>
      )}

      {results.length > 0 && (
        <Section title="新结果" to="/javis?tab=tasks">
          {results.slice(0, 4).map(t => (
            <TaskRow key={t.id} t={t} note={t.error && t.status !== 'done' ? plainText(t.error, 60) : t.files.length ? `${t.files.length} 个文件` : ''} />
          ))}
        </Section>
      )}

      {next.length > 0 && (
        <Section title="接下来" to="/tasks">
          <ol>
            {next.map(a => {
              const day = dayLabel(a.at, now);
              const head = day !== lastDay && day !== '今天' ? day : null;
              lastDay = day;
              return (
                <li key={a.id}>
                  {head && <div className="mt-3 mb-0.5 text-xs text-ink3">{head}</div>}
                  <Link to={a.to} className={ROW} title={a.title}>
                    <span className="w-10 flex-shrink-0 text-[13px] leading-5 text-ink2 num">{clock(a.at)}</span>
                    <span className="min-w-0 flex-1 text-[13px] leading-5 text-ink line-clamp-2">{a.title}</span>
                  </Link>
                </li>
              );
            })}
          </ol>
        </Section>
      )}

      {watching.length > 0 && (
        <Section title="盯着" to="/javis?tab=watches">
          {watching.slice(0, 4).map(w => (
            <Link key={w.id} to="/javis?tab=watches" className={ROW} title={w.note}>
              <EyeIcon className={`w-3.5 h-3.5 mt-[3px] flex-shrink-0 ${w.last_error ? 'text-bad' : w.status === 'paused' ? 'text-ink4' : 'text-ink3'}`} />
              <span className="min-w-0 flex-1 text-[13px] leading-5 text-ink line-clamp-2">{plainText(w.note, 70)}</span>
              {w.last_value && <span className="text-xs leading-5 text-ink2 num max-w-[72px] truncate">{w.last_value}</span>}
            </Link>
          ))}
        </Section>
      )}

      {notices.length > 0 && (
        <Section title="最近告诉过你" to="/javis?tab=notices">
          {notices.slice(0, NOTICES_MAX).map(n => {
            const at = Date.parse(n.created_at);
            return (
              <Link key={n.id} to="/javis?tab=notices" className={ROW}>
                <span className="min-w-0">
                  <span className="block text-[13px] leading-5 text-ink2 line-clamp-3">{plainText(n.text, 140)}</span>
                  <span className="block mt-0.5 text-xs text-ink3 num">{dayLabel(at, now)} {clock(at)}</span>
                </span>
              </Link>
            );
          })}
        </Section>
      )}

      {!asks.length && !live.length && !results.length && !next.length && !notices.length && !watching.length && (
        <p className="text-[13px] leading-relaxed text-ink3">
          案头是空的。交代一件事、让 Javis 到点提醒，或者让它替你盯着点什么，都会出现在这里。
        </p>
      )}
    </aside>
  );
}
