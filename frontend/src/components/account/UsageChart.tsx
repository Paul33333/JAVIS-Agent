import { useState } from 'react';
import { formatTokens } from '../../types';
import { axisTokens, niceCeiling, shortDay } from '../../utils/usage';

export interface UsageDay {
  date: string;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  cached_tokens: number;
}

/** Tokens per day, one series: thin columns from one baseline, a hover / arrow-
    key readout, and the same numbers as a table below (the tooltip never gates
    a value). One series needs no hue: the bars are ink, the day
    under the pointer darkest. */
export default function UsageChart({ daily }: { daily: UsageDay[] }) {
  const [active, setActive] = useState<number | null>(null);
  const top = niceCeiling(Math.max(0, ...daily.map(d => d.total_tokens)));
  const day = active != null ? daily[active] : undefined;
  const used = daily.filter(d => d.total_tokens > 0).reverse();

  const onKeyDown = (e: React.KeyboardEvent) => {
    if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
    e.preventDefault();
    const step = e.key === 'ArrowRight' ? 1 : -1;
    setActive(i => Math.min(daily.length - 1, Math.max(0, (i ?? daily.length) + step)));
  };

  // Keep the readout inside the plot: anchor it by the column's side.
  const position = active == null ? 0 : (active + 0.5) / daily.length;
  const anchor = position < 0.25 ? 'translateX(0)' : position > 0.75 ? 'translateX(-100%)' : 'translateX(-50%)';

  return (
    <div>
      <div className="flex gap-2">
        {/* Y axis */}
        <div className="relative w-9 flex-shrink-0 h-44 text-[11px] num text-ink3 text-right select-none" aria-hidden="true">
          <span className="absolute right-0 top-0 -translate-y-1/2">{axisTokens(top)}</span>
          <span className="absolute right-0 top-1/2 -translate-y-1/2">{axisTokens(top / 2)}</span>
          <span className="absolute right-0 bottom-0 translate-y-1/2">0</span>
        </div>

        {/* Plot */}
        <div
          role="group"
          tabIndex={0}
          aria-label="每日 token 用量，可用左右方向键逐日查看"
          onKeyDown={onKeyDown}
          onBlur={() => setActive(null)}
          onMouseLeave={() => setActive(null)}
          className="relative flex-1 min-w-0 h-44 rounded outline-none focus-visible:ring-2 focus-visible:ring-accent/25"
        >
          <div className="absolute inset-0 pointer-events-none" aria-hidden="true">
            <div className="absolute inset-x-0 top-0 border-t border-line" />
            <div className="absolute inset-x-0 top-1/2 border-t border-line" />
            <div className="absolute inset-x-0 bottom-0 border-t border-line" />
          </div>
          <div className="absolute inset-0 flex items-end gap-[2px]">
            {daily.map((d, i) => (
              // The full-height column is the hit target, not the painted bar.
              <div key={d.date} className="flex-1 min-w-0 h-full flex items-end justify-center"
                   onMouseEnter={() => setActive(i)}>
                {d.total_tokens > 0 && (
                  <div
                    className={`w-full max-w-[24px] rounded-t-[3px] transition-colors ${
                      active === i ? 'bg-ink' : 'bg-ink3/70'}`}
                    style={{ height: `max(2px, ${(d.total_tokens / top) * 100}%)` }}
                  />
                )}
              </div>
            ))}
          </div>

          {day && (
            <div
              role="status"
              className="absolute top-1 z-10 pointer-events-none whitespace-nowrap pop px-3 py-2 text-xs"
              style={{ left: `${position * 100}%`, transform: anchor }}
            >
              <div className="text-ink2">{day.date}</div>
              <div className="text-sm font-semibold num text-ink">
                {day.total_tokens.toLocaleString()}
                <span className="ml-1 text-[11px] font-normal text-ink2">tokens</span>
              </div>
              {day.total_tokens > 0 && (
                <div className="mt-1 space-y-0.5 num text-ink2">
                  <div>{formatTokens(day.prompt_tokens)} 输入 · {formatTokens(day.completion_tokens)} 输出</div>
                  <div>{formatTokens(day.cached_tokens)} 缓存命中</div>
                </div>
              )}
            </div>
          )}
        </div>
      </div>

      {/* X axis: the range's ends and middle, never a label per column. */}
      <div className="ml-11 mt-1.5 flex justify-between text-[11px] num text-ink3 select-none" aria-hidden="true">
        <span>{shortDay(daily[0].date)}</span>
        {daily.length > 2 && <span>{shortDay(daily[Math.floor(daily.length / 2)].date)}</span>}
        <span>{shortDay(daily[daily.length - 1].date)}</span>
      </div>

      {used.length > 0 && (
        <details className="mt-3 group">
          <summary className="cursor-pointer text-xs text-ink2 hover:text-ink select-none">
            查看每日明细
          </summary>
          <div className="mt-2 max-h-56 overflow-y-auto">
            <table className="w-full text-xs num">
              <thead className="text-ink3">
                <tr className="text-right">
                  <th scope="col" className="text-left font-medium py-1">日期</th>
                  <th scope="col" className="font-medium">总计</th>
                  <th scope="col" className="font-medium">输入</th>
                  <th scope="col" className="font-medium">输出</th>
                  <th scope="col" className="font-medium">缓存命中</th>
                </tr>
              </thead>
              <tbody className="text-ink2">
                {used.map(d => (
                  <tr key={d.date} className="text-right border-t border-line">
                    <td className="text-left py-1">{d.date}</td>
                    <td>{d.total_tokens.toLocaleString()}</td>
                    <td>{d.prompt_tokens.toLocaleString()}</td>
                    <td>{d.completion_tokens.toLocaleString()}</td>
                    <td>{d.cached_tokens.toLocaleString()}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </details>
      )}
    </div>
  );
}
