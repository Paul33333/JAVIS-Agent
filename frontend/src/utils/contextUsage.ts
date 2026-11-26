/** The main agent's context fill: how much of the model's window one request
    takes. Not token spend, which only ever grows and adds up every round. */
export interface ContextUsage {
  tokens: number;
  window: number;
  /** Where compaction fires, well short of the window: the output reservation
      counts against the window too. */
  threshold: number;
  compactions: number;
}

/** Share of the window, 0-100. */
export function contextPercent(u: ContextUsage): number {
  return u.window > 0 ? Math.min(100, (u.tokens / u.window) * 100) : 0;
}

export function formatPercent(percent: number): string {
  return percent > 0 && percent < 1 ? '<1%' : `${Math.round(percent)}%`;
}

export function formatTokens(n: number): string {
  if (n < 10_000) return n.toLocaleString('en-US');
  return `${(n / 10_000).toFixed(1).replace(/\.0$/, '')} 万`;
}

/** Close enough to the compaction point to be worth a different colour. */
export function nearCompaction(u: ContextUsage): boolean {
  return u.threshold > 0 && u.tokens >= u.threshold * 0.85;
}
