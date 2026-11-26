import { useState, useEffect, useRef, memo, useMemo } from 'react';
import type { MemoryWrite, Segment, SubagentSummary } from '../../types';
import { classifyCommand, toolLabelParts, touchesDesktop, isAsk } from '../../utils/command';
import { TOOL_ICONS, LoaderIcon, ChevronRightIcon, MonitorIcon, HandIcon, BrainIcon, Undo2Icon } from '../icons';
import { useChatStore } from '../../store/chatStore';
import { useMemoryStore } from '../../store/memoryStore';
import LookImage from './LookImage';
import SubagentProgress from './SubagentProgress';
import type { ParallelPos } from '../../utils/parallel';

interface ToolCallBlockProps {
  messageId: string;
  index: number;
  command: string;
  isPending: boolean;
  durationSec: number;
  /** Segment start (epoch s) — the live timer counts from here. */
  startTime: number;
  /** Responses belonging to this call — only the exit code surfaces here (the
      失败 badge); the full output lives in the ToolDetailPanel. A new array on
      every parent render; compared element by element (sameRowProps). */
  responses: Segment[];
  /** Set when this call ran in a parallel group (several calls of one model
      round started together): the group's size and this row's place in it.
      Primitives, not an object — the block is memo()ed. */
  parallelSize?: number;
  parallelPos?: ParallelPos;
  /** Sub-agents this call started: the stored trace + its summary (from the
      tool_call segment; a live turn finds its trace in the store). */
  traceId?: string;
  subagents?: SubagentSummary[];
  /** The model's label for the step (execute_bash `description`); toolLabel
      decides whether it is shown. */
  description?: string;
}

export function fmtDuration(seconds: number): string {
  if (seconds < 0.1) return '<0.1s';
  if (seconds < 60) return `${seconds.toFixed(1)}s`;
  const m = Math.floor(seconds / 60);
  const s = seconds - m * 60;
  return `${m}m ${s.toFixed(0)}s`;
}

/**
 * A single activity-feed step: one line of narrative ("搜索「…」· 3.2s").
 * Clicking it opens the right-side ToolDetailPanel with the command and its
 * parsed output — the row itself no longer expands inline.
 */
function ToolCallBlock({ messageId, index, command, isPending, durationSec, startTime, responses,
                        parallelSize, parallelPos, traceId, subagents, description }: ToolCallBlockProps) {
  const [elapsed, setElapsed] = useState(0);
  const finalElapsedRef = useRef<number | null>(null);

  const isSelected = useChatStore(s =>
    !!s.toolDetail && s.toolDetail.messageId === messageId && s.toolDetail.toolIndex === index);
  // While a human has taken over the desktop, a PARKED desktop action shows an
  // explicit "paused" state instead of a running spinner — the row is waiting
  // for the mouse, not working. (Other command types keep running on the code
  // sandbox, so only desktop-touching commands get the paused styling.)
  // Server truth (desktop_takeover SSE), not "this tab holds the control URL":
  // a takeover from another tab parks the agent just the same.
  const takeoverActive = useChatStore(s => s.takeoverActive);
  // The agent ASKED the user something and is waiting on THEM: the row says
  // so and clicking it goes to the answer surface (desktop window or the
  // question card), not to the command output.
  const humanRequest = useChatStore(s => s.humanRequest);
  const waitingOnUser = !!humanRequest && !humanRequest.toJavis && isPending && isAsk(command);
  const waitingKind = humanRequest?.kind;
  const parkedByTakeover = !waitingOnUser && isPending && takeoverActive && touchesDesktop(command);

  useEffect(() => {
    if (!isPending) {
      if (elapsed > 0) finalElapsedRef.current = elapsed;
      return;
    }
    // Count from the segment's own start (server event time), not from mount:
    // a replay after re-attach mounts this mid-run, and counting from mount
    // restarted a 5-minute step at 0.
    const tick = () => setElapsed(Math.max(0, Date.now() / 1000 - startTime));
    tick();
    const timer = setInterval(tick, 250);
    return () => clearInterval(timer);
  }, [isPending, startTime]); // eslint-disable-line react-hooks/exhaustive-deps

  const toolType = useMemo(() => classifyCommand(command), [command]);
  const ToolIcon = TOOL_ICONS[toolType];
  const displayDuration = isPending ? elapsed
    : (finalElapsedRef.current ?? durationSec);

  const { label: summary, detail } = useMemo(
    () => toolLabelParts(command, toolType, description),
    [command, toolType, description],
  );

  // Failure is visible on the row — no need to open the panel to notice it.
  const firstExit = responses.find(r => r.exitCode !== undefined)?.exitCode;
  const failed = !isPending && firstExit !== undefined && firstExit !== 0;

  const memoryWrite = responses.find(r => r.memory)?.memory;
  const lookImages = responses.flatMap(r => r.images ?? []);

  const body = (
    <>
    <button
      type="button"
      onClick={() => {
        if (waitingOnUser) {
          if (waitingKind === 'desktop') {
            useChatStore.getState().openDesktop();
          } else {
            document.getElementById('human-request-bar')
              ?.scrollIntoView({ behavior: 'smooth', block: 'center' });
            (document.getElementById('human-request-input') as HTMLTextAreaElement | null)
              ?.focus();
          }
          return;
        }
        useChatStore.getState().openToolDetail(messageId, index);
      }}
      title={waitingOnUser
        ? (waitingKind === 'desktop'
          ? '打开虚拟桌面，按提示完成操作'
          : '在下方回答 Javis 的问题')
        : detail ? `${detail}\n点击查看命令与输出` : '查看命令与输出'}
      // A flat one-line row, like the thinking row around it — a bordered card
      // per step made a 3-block-per-round wall. Only the hand-off keeps a box:
      // it is a call to action, not history.
      className={`group/row w-full flex items-center gap-2 mb-0.5 rounded-md text-left text-[13px] transition-colors ${
        waitingOnUser
          ? 'px-3 py-2 my-1 border border-warn/30 bg-warn-wash hover:brightness-95 text-ink2'
          : isSelected
          ? 'h-7 px-1.5 bg-wash2 text-ink'
          : 'h-7 px-1.5 text-ink2 hover:text-ink hover:bg-wash'
      }`}
    >
      {/* Tool-type icon / pending spinner / takeover-parked marker */}
      <span className="relative flex items-center justify-center w-3.5 h-3.5 flex-shrink-0">
        {waitingOnUser ? (
          <HandIcon className="w-3.5 h-3.5 text-warn animate-pulse" />
        ) : parkedByTakeover ? (
          <MonitorIcon className="w-3.5 h-3.5 text-warn" />
        ) : isPending ? (
          <LoaderIcon className="w-3.5 h-3.5 text-accent animate-spin-slow" />
        ) : (
          <ToolIcon className={`w-3.5 h-3.5 ${failed ? 'text-bad' : 'text-ink3'}`} />
        )}
      </span>

      {/* One-line narrative */}
      <span className={`truncate min-w-0 ${isPending && !waitingOnUser && !parkedByTakeover ? 'live-text' : ''}`}>
        {summary}
      </span>
      {failed && (
        <span className="flex-shrink-0 text-xs font-semibold text-bad">失败</span>
      )}

      <span className="ml-auto flex items-center gap-2 flex-shrink-0 text-xs num">
        {parallelPos === 'first' && parallelSize && (
          <span
            className="text-ink3"
            title={`这 ${parallelSize} 步在同一轮里同时执行`}
          >
            并行 ×{parallelSize}
          </span>
        )}
        <span className="text-ink4 opacity-0 group-hover/row:opacity-100">#{index}</span>
        {waitingOnUser ? (
          <span className="font-medium text-warn">
            {waitingKind === 'desktop' ? '等你操作 · 点此前往' : '等你回答 · 见下方'}
          </span>
        ) : parkedByTakeover ? (
          <span className="font-medium text-warn">
            人工接管 · 已暂停{displayDuration > 0 ? ` ${fmtDuration(displayDuration)}` : ''}
          </span>
        ) : isPending ? (
          <span className="text-accent">{displayDuration > 0 ? fmtDuration(displayDuration) : '…'}</span>
        ) : (
          <span className="text-ink3">{displayDuration > 0 ? fmtDuration(displayDuration) : ''}</span>
        )}
        <ChevronRightIcon className={`w-3.5 h-3.5 transition-opacity ${
          isSelected
            ? 'opacity-100 text-ink2'
            : 'opacity-0 group-hover/row:opacity-100 text-ink3'
        }`} />
      </span>
    </button>
    <SubagentProgress messageId={messageId} index={index} traceId={traceId} subagents={subagents} />
    {memoryWrite && <MemoryWriteNote write={memoryWrite} />}
    {lookImages.length > 0 && (
      // What the agent looked at — the model sees it, so the user should too.
      // A sibling of the row (the row is itself a button); opens the panel.
      <button
        type="button"
        onClick={() => useChatStore.getState().openToolDetail(messageId, index)}
        title="查看 Javis 看到的图片"
        className="flex flex-wrap gap-1.5 pl-7 -mt-0.5 mb-1.5 text-left"
      >
        {lookImages.slice(0, 6).map(url => <LookImage key={url} url={url} thumb />)}
        {lookImages.length > 6 && (
          <span className="h-14 px-2 flex items-center rounded-md border border-line text-xs text-ink3">
            +{lookImages.length - 6}
          </span>
        )}
      </button>
    )}
    </>
  );

  if (!parallelPos) return body;
  // A parallel group is bracketed by one thin line down its left edge, from
  // the first row's middle to the last row's middle, with a tick into each
  // row. The row's numbering stays its own (#N is the call's identity and
  // its share of the tool budget).
  return (
    <div className="relative pl-3" data-parallel={parallelPos}>
      <span
        aria-hidden
        className={`absolute left-1 w-px bg-line2 ${
          parallelPos === 'first' ? 'top-3.5 bottom-0'
            : parallelPos === 'last' ? 'top-0 h-3.5' : 'inset-y-0'
        }`}
      />
      <span aria-hidden className="absolute left-1 top-3.5 w-1.5 h-px bg-line2" />
      {body}
    </div>
  );
}

/** Under a row whose edit_file saved a memory write: what was remembered,
    and 撤销 (roll the file back to before this write; undoing the write that
    created a file deletes it). A sibling of the row, not inside it — the row
    is itself a button. */
function MemoryWriteNote({ write }: { write: MemoryWrite }) {
  const undone = useMemoryStore(s => !!s.undone[write.revision_id]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const undo = async () => {
    setBusy(true);
    setError(null);
    try {
      await useMemoryStore.getState().undoWrite(write);
    } catch (err) {
      setError(err instanceof Error ? err.message : '撤销失败');
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="flex items-center gap-1.5 h-6 pl-7 -mt-0.5 mb-0.5 text-xs text-ink3">
      <BrainIcon className="w-3 h-3 flex-shrink-0" />
      <span className="truncate">
        {undone ? '已撤销这次记忆写入' : `${write.created ? '新建' : '更新'}了${write.scope === 'project' ? '项目' : ''}记忆 · ${write.name}`}
      </span>
      {!undone && (
        <button type="button" onClick={undo} disabled={busy}
                title={write.created ? '撤销：删除这个新建的记忆文件' : '撤销：恢复到这次写入之前'}
                className="ml-1 inline-flex items-center gap-0.5 px-1.5 rounded text-ink3 hover:text-ink hover:bg-wash disabled:opacity-50">
          <Undo2Icon className="w-3 h-3" />撤销
        </button>
      )}
      {error && <span className="text-bad truncate">{error}</span>}
    </div>
  );
}

/**
 * memo() equality for a row. Every prop is compared by identity except
 * `responses`, which the parent rebuilds on each render: element by element.
 * The store copies the segment list on every streamed token but keeps each
 * unchanged segment object, so a settled row compares equal and is skipped —
 * without this a turn re-rendered all of its rows per token (measured: 196
 * rows per token at 200 calls, ~50 ms frames on a 4x-throttled CPU).
 */
export function sameRowProps(a: ToolCallBlockProps, b: ToolCallBlockProps): boolean {
  for (const key of Object.keys(b) as (keyof ToolCallBlockProps)[]) {
    if (key === 'responses') continue;
    if (!Object.is(a[key], b[key])) return false;
  }
  if (Object.keys(a).length !== Object.keys(b).length) return false;
  const x = a.responses, y = b.responses;
  if (x === y) return true;
  if (x.length !== y.length) return false;
  for (let i = 0; i < x.length; i++) if (x[i] !== y[i]) return false;
  return true;
}

export default memo(ToolCallBlock, sameRowProps);
