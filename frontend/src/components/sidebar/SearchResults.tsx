import Highlight from '../markdown/Highlight';
import type { SearchResult } from '../../types';
import { ArchivedChip, ProjectChip } from './ConversationItem';
import { formatTime } from './utils';
import { turnLabel } from '../../utils/turns';
import { BlockIcon } from '../javis/JavisEventCards';

const TASK_STATUS: Record<string, [string, string]> = {
  queued: ['排队中', 'text-ink3'],
  running: ['进行中', 'text-accent'],
  done: ['完成', 'text-ok'],
  failed: ['失败', 'text-bad'],
  cancelled: ['已停止', 'text-ink3'],
};

/** What a hit's conversation is (javis.md §P3.31): independent chats carry
    no chip — they are the default. */
function KindChip({ r }: { r: SearchResult }) {
  if (r.kind === 'mainline') {
    return <span className="flex-shrink-0 text-xs text-ink2">Javis 主线</span>;
  }
  if (r.kind === 'task') {
    const [label, cls] = TASK_STATUS[r.task_status ?? ''] ?? ['', ''];
    return (
      <span className={`flex-shrink-0 text-xs ${cls || 'text-ink3'}`}>
        任务{label && ` · ${label}`}
      </span>
    );
  }
  return null;
}

/** Server content-search hits: title + up to two question/answer snippets
    each, a click opens the conversation at the hit's turn. */
export default function SearchResults({ results, q, activeId, onOpen, projectNames, onKeyNav }: {
  results: SearchResult[]; q: string; activeId: string | null;
  onOpen: (id: string, turn?: number) => void;
  projectNames: Record<string, string>;
  /** Arrow keys on a hit: the sidebar's list navigation. */
  onKeyNav: (e: React.KeyboardEvent<HTMLButtonElement>) => void;
}) {
  if (results.length === 0) {
    return <div className="text-center py-8 text-xs text-ink3">没有找到包含「{q}」的对话</div>;
  }
  return (
    <div className="px-2 pt-1 pb-2 space-y-0.5">
      <div className="px-1 pb-1.5 text-xs text-ink3 font-semibold select-none">
        {results.length} 个对话包含「{q}」
      </div>
      {results.map(r => (
        <button
          key={r.conversation_id}
          data-search-hit={r.conversation_id}
          tabIndex={-1}
          onKeyDown={onKeyNav}
          onClick={() => onOpen(r.conversation_id, r.hits[0]?.turn)}
          className={`w-full text-left px-3 py-2 rounded-xl border transition-colors outline-none focus-visible:ring-2 focus-visible:ring-accent/25
            ${r.conversation_id === activeId
              ? 'bg-raised border-line'
              : 'border-transparent hover:bg-wash'}`}
        >
          <div className="flex items-center gap-1.5">
            <span className="truncate text-[13px] font-medium text-ink">
              <Highlight text={r.title || '新对话'} q={r.title_hit ? q : ''} />
            </span>
            <KindChip r={r} />
            {r.project_id && projectNames[r.project_id] && <ProjectChip name={projectNames[r.project_id]} />}
            {r.archived && <ArchivedChip />}
            <span className="ml-auto flex-shrink-0 text-xs text-ink4">{formatTime(r.updated_at)}</span>
          </div>
          {r.hits.map((h, i) => {
            // A Javis event turn: its label, not the text written for the
            // model; the snippet too only when the match is past the head.
            const event = h.source === 'event' && h.head
              ? turnLabel({ id: '', role: 'user', content: h.head, segments: [], filesUrl: {}, picsUrl: [],
                            isStreaming: false, source: 'event' })
              : null;
            return (
              <div key={i}
                   onClick={e => { e.stopPropagation(); onOpen(r.conversation_id, h.turn); }}
                   className="mt-1 flex items-start gap-1.5 text-xs leading-relaxed text-ink2 hover:text-ink">
                <span className={`flex-shrink-0 text-xs
                  text-ink3`}>
                  {event ? '事件' : h.role === 'user' ? '问' : '答'}
                </span>
                {event ? (
                  <span className="min-w-0">
                    <span className="flex items-start gap-1">
                      {event.event && <span className="mt-[3px]"><BlockIcon b={event.event} className="w-3 h-3" /></span>}
                      <span className="line-clamp-2 break-all"><Highlight text={event.text} q={q} /></span>
                    </span>
                    {!h.match_in_head && (
                      <span className="line-clamp-2 break-all text-ink3"><Highlight text={h.snippet} q={q} /></span>
                    )}
                  </span>
                ) : (
                  <span className="line-clamp-2 break-all"><Highlight text={h.snippet} q={q} /></span>
                )}
              </div>
            );
          })}
        </button>
      ))}
    </div>
  );
}
