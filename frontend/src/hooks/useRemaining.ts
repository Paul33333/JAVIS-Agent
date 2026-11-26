import { useEffect, useState } from 'react';
import type { HumanRequest } from '../types';

/** `m:ss`, clamped at 0. */
export function fmtRemaining(sec: number): string {
  const s = Math.max(0, Math.floor(sec));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}

/** Seconds left before the agent stops waiting on `request` (ticks every
    second). Shared by the question card and the desktop hand-off card. */
export function useRemaining(request: HumanRequest | null): number {
  const [now, setNow] = useState(Date.now());
  const requestId = request?.requestId;
  useEffect(() => {
    if (!requestId) return;
    setNow(Date.now());
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, [requestId]);
  if (!request) return 0;
  return request.timeout - (now - request.startedAt) / 1000;
}
