import { useState, memo } from 'react';
import type { SourceItem } from '../../utils/sources';

/**
 * Favicon with graceful fallback: tries the site's own /favicon.ico (no
 * third-party favicon service — must work without Google reachability) and
 * falls back to a letter avatar.
 */
export function Favicon({ host, size = 16 }: { host: string; size?: number }) {
  const [failed, setFailed] = useState(false);
  if (failed) {
    return (
      <span
        className="inline-flex items-center justify-center rounded-full bg-wash2 text-ink2 font-semibold flex-shrink-0 select-none"
        style={{ width: size, height: size, fontSize: size * 0.55 }}
      >
        {host[0]?.toUpperCase() || '?'}
      </span>
    );
  }
  return (
    <img
      src={`https://${host}/favicon.ico`}
      alt=""
      loading="lazy"
      onError={() => setFailed(true)}
      className="rounded-sm flex-shrink-0 bg-raised"
      style={{ width: size, height: size }}
    />
  );
}

interface SourcesBarProps {
  sources: SourceItem[];
}

function SourcesBar({ sources }: SourcesBarProps) {
  const [expanded, setExpanded] = useState(false);

  if (sources.length === 0) return null;

  const uniqueHosts: string[] = [];
  for (const s of sources) {
    if (!uniqueHosts.includes(s.host)) uniqueHosts.push(s.host);
  }

  return (
    <div className="min-w-0">
      {/* Collapsed row: stacked favicons + count */}
      <button
        onClick={() => setExpanded(e => !e)}
        className="flex items-center gap-2 h-7 px-2 rounded-lg text-ink3 hover:text-ink hover:bg-wash transition-colors"
      >
        <span className="flex items-center">
          {uniqueHosts.slice(0, 4).map((host, i) => (
            <span
              key={host}
              className="inline-flex rounded-full ring-2 ring-page"
              style={{ marginLeft: i === 0 ? 0 : -5, zIndex: 4 - i }}
            >
              <Favicon host={host} size={16} />
            </span>
          ))}
        </span>
        <span className="text-xs num whitespace-nowrap">
          {sources.length} 个来源
        </span>
        <svg
          className={`w-3 h-3 text-ink3 transition-transform ${expanded ? 'rotate-180' : ''}`}
          viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round"
        >
          <polyline points="6 9 12 15 18 9" />
        </svg>
      </button>

      {/* Expanded list */}
      {expanded && (
        <div className="mt-2 grid grid-cols-1 sm:grid-cols-2 gap-1.5 max-h-[320px] overflow-y-auto scrollbar-thin pr-1">
          {sources.map((s) => (
            <a
              key={s.url}
              href={s.url}
              target="_blank"
              rel="noopener noreferrer"
              className="flex items-start gap-2.5 px-2 py-1.5 rounded-lg hover:bg-wash no-underline transition-colors min-w-0"
            >
              <span className="mt-0.5">
                <Favicon host={s.host} size={16} />
              </span>
              <span className="flex flex-col min-w-0">
                <span className="text-xs font-medium text-ink truncate">
                  {s.title || s.host}
                </span>
                <span className="text-xs text-ink3 truncate">
                  {s.host}
                </span>
              </span>
            </a>
          ))}
        </div>
      )}
    </div>
  );
}

export default memo(SourcesBar);
