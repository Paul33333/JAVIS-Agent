/**
 * Sub-agent trajectories: the flat event stream of one tool call
 * (`subagent_trace` SSE events, or the stored trace) folded into agents with
 * their steps. Events of one agent are ordered by `seq` (a re-attach replays,
 * and the backend's final read of the trace file may repeat what the live tail
 * already sent — duplicates are dropped by agent + seq).
 *
 * A nested sub-agent names its parent agent and the parent's tool call that
 * started it; it is listed under that step (`children`).
 */
import type { SubagentStatus, SubagentSummary, SubagentTraceEvent } from '../types';
import { classifyCommand, toolLabelParts, type ToolType } from './command';

export interface TraceResult {
  exitCode: number;
  stdout: string;
  stderr: string;
  duration: number;
  ts: number;
}

export interface TraceStep {
  kind: 'text' | 'tool';
  ts: number;
  text?: string;
  call?: string;
  tool?: string;
  command?: string;
  /** The model's label for the step (execute_bash `description`), if any. */
  description?: string;
  result?: TraceResult;
  /** Sub-agents this tool call started. */
  children: string[];
}

export interface TraceAgent {
  id: string;
  name: string;
  task: string;
  parent: string | null;
  parentCall: string | null;
  resumed: boolean;
  status: SubagentStatus;
  startTs: number;
  endTs: number | null;
  toolCalls: number;
  result: string;
  steps: TraceStep[];
  /** Every sub-agent it started (also those not matched to a step). */
  childIds: string[];
}

export interface TraceModel {
  agents: Record<string, TraceAgent>;
  /** Top-level agents, in start order. */
  roots: string[];
}

export const STATUS_LABEL: Record<SubagentStatus, string> = {
  running: '运行中',
  done: '完成',
  error: '出错',
  timeout: '超时停止',
  limit: '达到步数上限',
  stopped: '已中止',
  cancelled: '已取消',
};

export function isBadStatus(s: SubagentStatus): boolean {
  return s === 'error' || s === 'stopped' || s === 'cancelled';
}

/** Merge new events into a list, dropping ones already in it (agent + seq). */
export function mergeTraceEvents(prev: SubagentTraceEvent[], incoming: SubagentTraceEvent[]): SubagentTraceEvent[] {
  if (incoming.length === 0) return prev;
  const seen = new Set(prev.map(e => `${e.agent}:${e.seq}`));
  const add: SubagentTraceEvent[] = [];
  for (const e of incoming) {
    const k = `${e.agent}:${e.seq}`;
    if (seen.has(k)) continue;
    seen.add(k);
    add.push(e);
  }
  return add.length ? [...prev, ...add] : prev;
}

export function buildTrace(events: SubagentTraceEvent[]): TraceModel {
  const byAgent = new Map<string, SubagentTraceEvent[]>();
  for (const e of events) {
    if (!e || typeof e.agent !== 'string') continue;
    const list = byAgent.get(e.agent);
    if (list) list.push(e); else byAgent.set(e.agent, [e]);
  }
  const agents: Record<string, TraceAgent> = {};
  for (const [id, list] of byAgent) {
    list.sort((a, b) => a.seq - b.seq);
    const a: TraceAgent = {
      id, name: 'sub-agent', task: '', parent: null, parentCall: null, resumed: false,
      status: 'running', startTs: list[0].ts, endTs: null, toolCalls: 0, result: '',
      steps: [], childIds: [],
    };
    const byCall = new Map<string, TraceStep>();
    for (const e of list) {
      switch (e.kind) {
        case 'start':
          a.name = e.name || a.name;
          a.task = e.task || '';
          a.parent = e.parent ?? null;
          a.parentCall = e.parent_call ?? null;
          a.resumed = !!e.resumed;
          a.startTs = e.ts;
          break;
        case 'text':
          if (e.text) a.steps.push({ kind: 'text', ts: e.ts, text: e.text, children: [] });
          break;
        case 'tool': {
          const step: TraceStep = {
            kind: 'tool', ts: e.ts, call: e.call, tool: e.tool, command: e.command ?? '', children: [],
            ...(e.description ? { description: e.description } : {}),
          };
          a.steps.push(step);
          a.toolCalls += 1;
          if (e.call) byCall.set(e.call, step);
          break;
        }
        case 'result': {
          let step = e.call ? byCall.get(e.call) : undefined;
          if (!step) {
            // its `tool` event was dropped (cap) — still show the output
            step = { kind: 'tool', ts: e.ts, call: e.call, command: '', children: [] };
            a.steps.push(step);
            if (e.call) byCall.set(e.call, step);
          }
          step.result = {
            exitCode: e.exit_code ?? -1, stdout: e.stdout ?? '', stderr: e.stderr ?? '',
            duration: e.duration ?? 0, ts: e.ts,
          };
          break;
        }
        case 'end':
          a.status = e.status ?? 'done';
          a.endTs = e.ts;
          a.toolCalls = Math.max(a.toolCalls, e.tool_calls ?? 0);
          a.result = e.result ?? '';
          break;
      }
    }
    agents[id] = a;
  }
  const roots: string[] = [];
  for (const a of Object.values(agents)) {
    const parent = a.parent ? agents[a.parent] : undefined;
    if (!parent) { roots.push(a.id); continue; }
    parent.childIds.push(a.id);
    const step = a.parentCall ? parent.steps.find(s => s.call === a.parentCall) : undefined;
    if (step) step.children.push(a.id);
  }
  const byStart = (x: string, y: string) => agents[x].startTs - agents[y].startTs;
  roots.sort(byStart);
  for (const a of Object.values(agents)) {
    a.childIds.sort(byStart);
    for (const s of a.steps) s.children.sort(byStart);
  }
  return { agents, roots };
}

/**
 * A trace whose turn is over (stopped by the user, or the stream lost) can
 * still have agents that never reported their end — the backend closes them
 * only for a turn that finishes. Shown as 已中止, ended at their last event,
 * instead of spinning forever.
 */
export function settleTrace(model: TraceModel): TraceModel {
  const open = Object.values(model.agents).filter(a => a.status === 'running');
  if (open.length === 0) return model;
  const agents = { ...model.agents };
  for (const a of open) {
    const last = Math.max(a.startTs, ...a.steps.map(s => s.result?.ts ?? s.ts));
    agents[a.id] = { ...a, status: 'stopped', endTs: last };
  }
  return { ...model, agents };
}

export function agentElapsed(a: { startTs: number; endTs: number | null }, nowSec: number): number {
  return Math.max(0, (a.endTs ?? nowSec) - a.startTs);
}

/** One line for what a step is / was doing, its tool type for the icon, and
    the rule-based label when the description took the line (toolLabelParts). */
export function describeStep(step: TraceStep): { label: string; toolType: ToolType | null; detail?: string | null } {
  if (step.kind === 'text') {
    const line = (step.text || '').trim().split('\n').find(l => l.trim()) || '';
    return { label: line.length > 80 ? `${line.slice(0, 80)}…` : line, toolType: null };
  }
  const cmd = step.command || '';
  if (!cmd) return { label: '（命令未记录）', toolType: 'bash' };
  const toolType = classifyCommand(cmd);
  return { ...toolLabelParts(cmd, toolType, step.description), toolType };
}

/** What the feed row says about a running agent: its newest step. */
export function latestActivity(a: TraceAgent): { label: string; toolType: ToolType | null; pending: boolean } | null {
  for (let i = a.steps.length - 1; i >= 0; i--) {
    const s = a.steps[i];
    const d = describeStep(s);
    if (!d.label) continue;
    return { ...d, pending: s.kind === 'tool' && !s.result };
  }
  return null;
}

/** Top-level agents for the feed row: live trace when there is one, else the
    summary stored on the segment. */
export function rowAgents(model: TraceModel | null, stored: SubagentSummary[] | undefined) {
  if (model && model.roots.length) {
    return model.roots.map(id => {
      const a = model.agents[id];
      return { id, name: a.name, status: a.status, toolCalls: a.toolCalls, startTs: a.startTs,
               endTs: a.endTs, elapsed: null as number | null, activity: latestActivity(a) };
    });
  }
  return (stored ?? []).map(s => ({
    id: s.id, name: s.name, status: s.status, toolCalls: s.tool_calls, startTs: 0,
    endTs: null as number | null, elapsed: s.elapsed as number | null, activity: null,
  }));
}
