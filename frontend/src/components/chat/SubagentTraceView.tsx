/**
 * The tool panel's view of a tool call that started sub-agents: their
 * trajectories, step by step, live while they run.
 *
 * - One tab per top-level sub-agent of the call (`&` + `wait` parallel ones,
 *   or several `--background` starts in one command).
 * - The selected agent: its task, then its steps — what it wrote each round,
 *   and every tool call as a one-line row with the same icons and narrative
 *   as the main feed. A running list follows its newest step until the user
 *   scrolls up (same rules as the transcript).
 * - A row opens the step: its command and output, reusing the panel's own
 *   output blocks. A sub-agent the step started is listed under it and opens
 *   one level down (breadcrumb back up).
 * - Once the agent is over: its final result.
 *
 * Opens on the sub-agent the user clicked (`focus`), else the first one still
 * running, else the first. Picking a tab, a step or a nested agent is
 * inspecting: it ends 跟随最新 (`onInspect`); turning following back on
 * returns here to the default view.
 */
import { useEffect, useMemo, useRef, useState } from 'react';
import type { TraceAgent, TraceModel, TraceStep } from '../../utils/subagentTrace';
import { STATUS_LABEL, agentElapsed, describeStep, isBadStatus } from '../../utils/subagentTrace';
import type { TraceState } from '../../store/chat/traceSlice';
import type { SubagentFocus } from '../../store/chat/uiSlice';
import { } from '../../utils/command';
import { useAutoScroll } from '../../hooks/useAutoScroll';
import { CopyButton, OutputBlock } from './OutputBlock';
import MarkdownContent from '../markdown/MarkdownContent';
import { fmtDuration } from './ToolCallBlock';
import { TOOL_ICONS, LoaderIcon, ChevronRightIcon, ChevronLeftIcon, BotIcon } from '../icons';

interface Props {
  model: TraceModel | null;
  trace: TraceState | undefined;
  /** Selection identity: a new step of the main agent resets the view. */
  resetKey: string;
  maximized: boolean;
  /** The sub-agent the user asked for (null: none in particular). */
  focus?: SubagentFocus | null;
  /** 跟随最新 is on for this panel. */
  following?: boolean;
  /** The user picked something to look at: following must stop. */
  onInspect?: () => void;
}

/** The top-level agent a focus names: by id, else the newest of that name
    (a background job continued with `send` starts a new agent, same name). */
function resolveFocus(model: TraceModel | null, focus: SubagentFocus | null | undefined): string | undefined {
  if (!model || !focus) return undefined;
  if (focus.agent && model.roots.includes(focus.agent)) return focus.agent;
  if (focus.name) {
    const named = model.roots.filter(id => model.agents[id].name === focus.name);
    return named[named.length - 1];
  }
  return undefined;
}

function StatusBadge({ status }: { status: TraceAgent['status'] }) {
  const tone = status === 'running'
    ? 'text-accent'
    : isBadStatus(status)
      ? 'text-bad'
      : status === 'done'
        ? 'text-ok'
        : 'text-warn';
  return (
    <span className={`inline-flex items-center gap-1 text-xs font-medium leading-5 flex-shrink-0 ${tone}`}>
      {status === 'running' && <LoaderIcon className="w-3 h-3 animate-spin-slow" />}
      {STATUS_LABEL[status] ?? status}
    </span>
  );
}

function useNow(active: boolean): number {
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    if (!active) return;
    const t = setInterval(() => setNow(Date.now() / 1000), 1000);
    return () => clearInterval(t);
  }, [active]);
  return now;
}

export default function SubagentTraceView({ model, trace, resetKey, maximized, focus, following, onInspect }: Props) {
  const [rootSel, setRootSel] = useState<string | null>(null);
  const [path, setPath] = useState<string[]>([]);
  const [openStep, setOpenStep] = useState<number | null>(null);
  // A new main-agent step, a new click naming an agent, or following turned
  // back ON: start from the default view (the focus, if any, picks the tab).
  // Only the off → on edge: the on → off edge IS the user's click, and
  // resetting there would undo what they just picked.
  const wasFollowing = useRef(!!following);
  const resumed = !!following && !wasFollowing.current;
  useEffect(() => {
    wasFollowing.current = !!following;
  }, [following]);
  useEffect(() => {
    setRootSel(null);
    setPath([]);
    setOpenStep(null);
  }, [resetKey, focus?.n]);
  useEffect(() => {
    if (!resumed) return;
    setRootSel(null);
    setPath([]);
    setOpenStep(null);
  }, [resumed]);

  const roots = model?.roots ?? [];
  // Until a tab is picked: the agent the user clicked, else the first one
  // still running, else the first. Resolved on every render, so a focus
  // arriving before a stored trace has loaded still lands.
  const activeRoot = rootSel && roots.includes(rootSel)
    ? rootSel
    : resolveFocus(model, focus)
      ?? roots.find(id => model!.agents[id].status === 'running') ?? roots[0];
  const currentId = path.length ? path[path.length - 1] : activeRoot;
  const agent = currentId && model ? model.agents[currentId] : undefined;
  const running = agent?.status === 'running';
  const now = useNow(!!running);

  const lastStep = agent?.steps[agent.steps.length - 1];
  const tailKey = agent ? `${agent.steps.length}:${lastStep?.result ? 1 : 0}:${agent.status}` : '';
  const { ref: listRef } = useAutoScroll<HTMLDivElement>(tailKey, `${resetKey}:${currentId}`, !!running);

  if (!model || !agent) {
    return (
      <div className="h-full flex flex-col items-center justify-center gap-2 text-sm text-ink3">
        {trace?.status === 'error' ? (
          <span>{trace.error || '子代理的过程加载失败'}</span>
        ) : (
          <>
            <LoaderIcon className="w-5 h-5 animate-spin-slow text-accent" />
            <span>{trace?.status === 'loading' ? '正在加载子代理的过程…' : '子代理正在启动…'}</span>
          </>
        )}
      </div>
    );
  }

  const inspect = () => onInspect?.();
  const selectRoot = (id: string) => { inspect(); setRootSel(id); setPath([]); setOpenStep(null); };
  const enterChild = (id: string) => { inspect(); setPath(p => [...p, id]); setOpenStep(null); };
  const openAt = (i: number | null) => { inspect(); setOpenStep(i); };

  return (
    <div className="h-full min-h-0 flex flex-col gap-2">
      {roots.length > 1 && path.length === 0 && openStep === null && (
        <div className="flex-shrink-0 flex gap-1 overflow-x-auto pb-0.5" role="tablist">
          {roots.map(id => {
            const a = model.agents[id];
            const on = id === activeRoot;
            return (
              <button
                key={id}
                type="button"
                role="tab"
                aria-selected={on}
                onClick={() => selectRoot(id)}
                className={`flex items-center gap-1.5 px-2 h-7 rounded-md text-xs whitespace-nowrap transition-colors ${
                  on
                    ? 'bg-warn-wash text-warn font-medium'
                    : 'text-ink2 hover:bg-wash'
                }`}
              >
                {a.status === 'running'
                  ? <LoaderIcon className="w-3 h-3 animate-spin-slow" />
                  : <span className={`text-[10px] ${isBadStatus(a.status) ? 'text-bad' : 'text-ok'}`}>●</span>}
                {a.name}
              </button>
            );
          })}
        </div>
      )}

      {(path.length > 0 || openStep !== null) && (
        <Breadcrumb
          model={model}
          trail={[activeRoot!, ...path]}
          stepOpen={openStep !== null}
          onPick={depth => { inspect(); setPath(path.slice(0, depth)); setOpenStep(null); }}
        />
      )}

      {openStep !== null && agent.steps[openStep] ? (
        <StepDetail
          step={agent.steps[openStep]}
          live={running && openStep === agent.steps.length - 1}
          now={now}
          maximized={maximized}
          onPrev={openStep > 0 ? () => openAt(prevToolStep(agent, openStep)) : undefined}
          onNext={nextToolStep(agent, openStep) !== null ? () => openAt(nextToolStep(agent, openStep)) : undefined}
          model={model}
          onEnterChild={enterChild}
        />
      ) : (
        <>
          <AgentHeader agent={agent} now={now} />
          <div ref={listRef} className="flex-1 min-h-0 overflow-y-auto pr-0.5" data-subagent-steps>
            {agent.steps.length === 0 && running && (
              <div className="flex items-center gap-2 h-7 px-1.5 text-[13px] text-ink3">
                <LoaderIcon className="w-3 h-3 animate-spin-slow text-accent" />正在思考第一步…
              </div>
            )}
            {agent.steps.map((s, i) => (
              s.kind === 'text'
                ? <NarrationStep key={i} text={s.text || ''} />
                : (
                  <div key={i}>
                    <ToolStepRow step={s} running={running && !s.result} now={now} onOpen={() => openAt(i)} />
                    {s.children.map(cid => (
                      <ChildAgentRow key={cid} agent={model.agents[cid]} now={now} onOpen={() => enterChild(cid)} />
                    ))}
                  </div>
                )
            ))}
            {running && lastStep?.kind === 'text' && (
              <div className="flex items-center gap-2 h-7 px-1.5 text-[13px] text-ink3">
                <LoaderIcon className="w-3 h-3 animate-spin-slow text-accent" />准备下一步…
              </div>
            )}
            {/* Children not tied to a recorded step (their tool event was capped). */}
            {agent.childIds.filter(cid => !agent.steps.some(s => s.children.includes(cid))).map(cid => (
              <ChildAgentRow key={cid} agent={model.agents[cid]} now={now} onOpen={() => enterChild(cid)} />
            ))}
            {!running && <FinalResult agent={agent} />}
          </div>
        </>
      )}
    </div>
  );
}

function prevToolStep(agent: TraceAgent, from: number): number {
  for (let i = from - 1; i >= 0; i--) if (agent.steps[i].kind === 'tool') return i;
  return from;
}

function nextToolStep(agent: TraceAgent, from: number): number | null {
  for (let i = from + 1; i < agent.steps.length; i++) if (agent.steps[i].kind === 'tool') return i;
  return null;
}

function Breadcrumb({ model, trail, stepOpen, onPick }: {
  model: TraceModel; trail: string[]; stepOpen: boolean; onPick: (depth: number) => void;
}) {
  // depth = how many entries of `path` (trail minus the root) stay open
  const last = stepOpen ? trail.length : trail.length - 1;
  return (
    <div className="flex-shrink-0 flex items-center gap-1 min-w-0 text-xs text-ink2">
      <button
        type="button"
        onClick={() => onPick(stepOpen ? trail.length - 1 : trail.length - 2)}
        className="flex items-center gap-0.5 px-1.5 h-6 rounded hover:bg-wash flex-shrink-0"
        title="返回上一层"
      >
        <ChevronLeftIcon className="w-3.5 h-3.5" />返回
      </button>
      <span className="flex items-center gap-1 min-w-0 overflow-hidden">
        {trail.map((id, i) => (
          <span key={id} className="flex items-center gap-1 min-w-0">
            {i > 0 && <ChevronRightIcon className="w-3 h-3 flex-shrink-0 text-ink4" />}
            {i < last ? (
              <button type="button" onClick={() => onPick(i)} className="truncate hover:text-ink hover:underline">
                {model.agents[id]?.name ?? id}
              </button>
            ) : (
              <span className="truncate font-medium text-ink">{model.agents[id]?.name ?? id}</span>
            )}
          </span>
        ))}
        {stepOpen && (
          <>
            <ChevronRightIcon className="w-3 h-3 flex-shrink-0 text-ink4" />
            <span className="font-medium text-ink flex-shrink-0">步骤详情</span>
          </>
        )}
      </span>
    </div>
  );
}

function AgentHeader({ agent, now }: { agent: TraceAgent; now: number }) {
  const [taskOpen, setTaskOpen] = useState(false);
  const elapsed = agentElapsed(agent, now);
  return (
    <div className="flex-shrink-0 rounded-lg border border-line px-3 py-2 bg-wash">
      <div className="flex items-center gap-2 min-w-0">
        <BotIcon className="w-4 h-4 flex-shrink-0 text-warn" />
        <span className="text-sm font-semibold text-ink truncate">{agent.name}</span>
        <StatusBadge status={agent.status} />
        <span className="ml-auto text-xs num text-ink3 flex-shrink-0">
          {agent.toolCalls} 步{elapsed > 0 ? ` · ${fmtDuration(elapsed)}` : ''}
        </span>
      </div>
      {agent.task && (
        <button
          type="button"
          onClick={() => setTaskOpen(o => !o)}
          className={`mt-1 w-full text-left text-xs text-ink2 whitespace-pre-wrap break-words ${taskOpen ? '' : 'line-clamp-2'}`}
          title={taskOpen ? '收起任务' : '展开完整任务'}
        >
          <span className="text-ink3">{agent.resumed ? '追加指令：' : '任务：'}</span>{agent.task}
        </button>
      )}
    </div>
  );
}

function NarrationStep({ text }: { text: string }) {
  const [open, setOpen] = useState(false);
  const long = text.length > 280 || text.split('\n').length > 4;
  return (
    <div
      className={`px-1.5 py-1 mb-0.5 text-[13px] leading-relaxed text-ink2 whitespace-pre-wrap break-words ${
        long && !open ? 'line-clamp-4 cursor-pointer' : ''} ${long ? 'cursor-pointer' : ''}`}
      onClick={long ? () => setOpen(o => !o) : undefined}
      title={long ? (open ? '收起' : '展开全文') : undefined}
    >
      {text}
    </div>
  );
}

function ToolStepRow({ step, running, now, onOpen }: {
  step: TraceStep; running: boolean; now: number; onOpen: () => void;
}) {
  const { label, toolType, detail } = useMemo(() => describeStep(step), [step]);
  const type = toolType ?? 'bash';
  const Icon = TOOL_ICONS[type];
  const failed = !!step.result && step.result.exitCode !== 0;
  const dur = step.result ? step.result.duration : Math.max(0, now - step.ts);
  return (
    <button
      type="button"
      onClick={onOpen}
      className="group/row w-full flex items-center gap-2 h-7 px-1.5 mb-0.5 rounded-md text-left text-[13px] text-ink2 hover:text-ink hover:bg-wash"
      title={detail ? `${detail}\n点击查看命令与输出` : '查看命令与输出'}
    >
      <span className="relative flex items-center justify-center w-3.5 h-3.5 flex-shrink-0">
        {running ? (
          <>
            <LoaderIcon className={`relative w-3 h-3 text-accent animate-spin-slow`} />
          </>
        ) : <Icon className={`w-3.5 h-3.5 text-ink3`} />}
      </span>
      <span className={`truncate min-w-0 ${running ? 'text-ink' : ''}`}>{label}</span>
      {failed && <span className="flex-shrink-0 text-xs font-semibold text-bad">失败</span>}
      <span className="ml-auto flex items-center gap-2 flex-shrink-0 text-xs num">
        <span className={running ? `text-accent` : 'text-ink3'}>
          {dur > 0 ? fmtDuration(dur) : running ? '…' : ''}
        </span>
        <ChevronRightIcon className="w-3.5 h-3.5 opacity-0 group-hover/row:opacity-100 text-ink3 transition-opacity" />
      </span>
    </button>
  );
}

function ChildAgentRow({ agent, now, onOpen }: { agent: TraceAgent | undefined; now: number; onOpen: () => void }) {
  if (!agent) return null;
  const elapsed = agentElapsed(agent, now);
  return (
    <button
      type="button"
      onClick={onOpen}
      className="group/row w-full flex items-center gap-2 h-7 pl-6 pr-1.5 mb-0.5 rounded-md text-left text-xs text-ink2 hover:bg-warn-wash"
      title="进入这个子代理的过程"
    >
      <BotIcon className="w-3.5 h-3.5 flex-shrink-0 text-warn" />
      <span className="truncate min-w-0 font-medium text-ink2">{agent.name}</span>
      <StatusBadge status={agent.status} />
      <span className="ml-auto flex items-center gap-2 flex-shrink-0 text-xs num text-ink3">
        {agent.toolCalls} 步{elapsed > 0 ? ` · ${fmtDuration(elapsed)}` : ''}
        <ChevronRightIcon className="w-3.5 h-3.5" />
      </span>
    </button>
  );
}

function FinalResult({ agent }: { agent: TraceAgent }) {
  const [open, setOpen] = useState(false);
  if (!agent.result.trim()) {
    return isBadStatus(agent.status) ? (
      <div className="mt-2 px-3 py-2 rounded-lg border border-bad/30 text-xs text-bad">
        子代理{STATUS_LABEL[agent.status]}，没有返回结果
      </div>
    ) : null;
  }
  const long = agent.result.length > 1500;
  return (
    <div className="mt-2 rounded-lg border border-ok/30 overflow-hidden" data-subagent-result>
      <div className="flex items-center justify-between pl-3 pr-1.5 py-1 bg-ok-wash">
        <span className="text-xs uppercase tracking-wider font-semibold text-ok">
          交回的结果
        </span>
        <CopyButton text={agent.result} />
      </div>
      <div className={`px-3 py-2 text-[13px] ${long && !open ? 'max-h-72 overflow-hidden' : ''}`}>
        <MarkdownContent content={agent.result} />
      </div>
      {long && (
        <button
          type="button"
          onClick={() => setOpen(o => !o)}
          className="w-full px-3 py-1.5 border-t border-line text-xs text-ink3 hover:text-ink2 hover:bg-wash"
        >
          {open ? '收起' : '展开全部'}
        </button>
      )}
    </div>
  );
}

function StepDetail({ step, live, now, maximized, onPrev, onNext, model, onEnterChild }: {
  step: TraceStep; live: boolean; now: number; maximized: boolean;
  onPrev?: () => void; onNext?: () => void;
  model: TraceModel; onEnterChild: (id: string) => void;
}) {
  const { label, toolType, detail } = describeStep(step);
  const type = toolType ?? 'bash';
  const Icon = TOOL_ICONS[type];
  const r = step.result;
  const pending = !r;
  const dur = r ? r.duration : Math.max(0, now - step.ts);
  return (
    <div className="flex-1 min-h-0 flex flex-col gap-2">
      <div className="flex-shrink-0 flex items-center gap-2 min-w-0">
        {pending && live
          ? <LoaderIcon className={`w-4 h-4 text-accent animate-spin-slow flex-shrink-0`} />
          : <Icon className={`w-4 h-4 text-ink3 flex-shrink-0`} />}
        <span className="text-sm font-medium text-ink truncate" title={detail ?? label}>{label}</span>
        <span className="ml-auto flex items-center gap-1.5 flex-shrink-0 text-xs num">
          {dur > 0 && <span className="text-ink3">{fmtDuration(dur)}</span>}
          {r && (
            <span className={`font-semibold ${r.exitCode === 0 ? 'text-ok' : 'text-bad'}`}>
              exit={r.exitCode}
            </span>
          )}
          <button type="button" onClick={onPrev} disabled={!onPrev} aria-label="上一步" title="上一步"
                  className="w-6 h-6 flex items-center justify-center rounded hover:bg-wash disabled:opacity-30">
            <ChevronLeftIcon className="w-3.5 h-3.5" />
          </button>
          <button type="button" onClick={onNext} disabled={!onNext} aria-label="下一步" title="下一步"
                  className="w-6 h-6 flex items-center justify-center rounded hover:bg-wash disabled:opacity-30">
            <ChevronRightIcon className="w-3.5 h-3.5" />
          </button>
        </span>
      </div>
      <div className="flex-shrink-0 rounded-lg overflow-hidden border border-line bg-solid">
        <div className="flex items-center justify-between pl-3 pr-1.5 py-1.5 bg-solid border-b border-line">
          <span className="text-xs text-ink3 uppercase tracking-wider font-semibold">命令</span>
          <CopyButton text={step.command || ''} light />
        </div>
        <pre className={`m-0 px-3 py-2.5 overflow-y-auto text-xs leading-relaxed font-mono text-ink whitespace-pre-wrap break-words
                         ${maximized ? 'max-h-[40vh]' : 'max-h-[200px]'}`}>
          <span className="text-ok select-none">$ </span>{step.command || '（命令未记录）'}
        </pre>
      </div>
      <div className="flex-1 min-h-0 overflow-y-auto flex flex-col gap-2">
        {step.children.map(cid => (
          <ChildAgentRow key={cid} agent={model.agents[cid]} now={now} onOpen={() => onEnterChild(cid)} />
        ))}
        {pending ? (
          <div className="py-8 flex flex-col items-center gap-2 text-ink3">
            {live && <LoaderIcon className={`w-5 h-5 animate-spin-slow text-accent`} />}
            <span className="text-sm">{live ? '正在执行…' : '没有记录到输出'}</span>
          </div>
        ) : (
          <>
            {r!.stdout.trim() && <OutputBlock label="输出" text={r!.stdout} tone="default" />}
            {r!.stderr.trim() && (
              <OutputBlock label="错误输出 (stderr)" text={r!.stderr} tone={r!.exitCode !== 0 ? 'error' : 'warn'} />
            )}
            {!r!.stdout.trim() && !r!.stderr.trim() && (
              <div className="px-3 py-4 rounded-lg border border-line text-center text-xs text-ink3">
                命令无输出{r!.exitCode === 0 ? '，执行成功' : ''}
              </div>
            )}
            <p className="text-xs text-ink3">
              这里显示的是输出的开头和结尾；子代理看到的完整输出在它的工作目录和日志里。
            </p>
          </>
        )}
      </div>
    </div>
  );
}
