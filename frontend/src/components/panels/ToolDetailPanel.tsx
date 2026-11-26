/**
 * Right-side tool detail panel — the expanded view of one activity-feed step.
 *
 * Clicking a ToolCallBlock row selects {messageId, toolIndex} in the store and
 * this panel takes the right-side slot (priority: FilePreview > this >
 * WorkspacePanel). Top: the bash command, terminal-style. Bottom: the response
 * parsed out of its {exit_code, stdout, stderr} JSON shell — stdout as plain
 * terminal output, stderr as its own tinted section — never the raw JSON
 * string. While the streaming message's newest step is selected, the panel
 * follows new steps as they start (toggleable) and the command box tails the
 * characters as they stream in.
 *
 * A call that started sub-agents opens on their trajectories instead
 * (SubagentTraceView — live while they run, fetched once for a finished
 * turn); the 命令与输出 switch shows the call's own command and result.
 */
import { useState, useEffect, useMemo, useCallback, useRef } from 'react';
import { useShallow } from 'zustand/react/shallow';
import { useChatStore } from '../../store/chatStore';
import type { Message } from '../../types';
import { CopyButton, OutputBlock } from '../chat/OutputBlock';
import { classifyCommand, toolLabelParts, TOOL_TYPE_CONFIG } from '../../utils/command';
import { parseToolResponse } from '../../utils/toolResponse';
import { useResizablePanel, ResizeHandle } from '../../hooks/useResizablePanel';
import { useAutoScroll } from '../../hooks/useAutoScroll';
import LookImage from '../chat/LookImage';
import SubagentTraceView from '../chat/SubagentTraceView';
import { useToolTrace } from '../../hooks/useToolTrace';
import {
  TOOL_ICONS, LoaderIcon, XIcon, ChevronRightIcon,
  MaximizeIcon, MinimizeIcon,
} from '../icons';

function fmtDuration(seconds: number): string {
  if (seconds < 0.1) return '<0.1s';
  if (seconds < 60) return `${seconds.toFixed(1)}s`;
  const m = Math.floor(seconds / 60);
  const s = seconds - m * 60;
  return `${m}m ${s.toFixed(0)}s`;
}

const NO_SEGMENTS: Message['segments'] = [];

/** The selected message: almost always the last one (the live turn), so scan from the end. */
function selectedMessage(messages: Message[], id: string): Message | undefined {
  for (let i = messages.length - 1; i >= 0; i--) if (messages[i].id === id) return messages[i];
  return undefined;
}

export default function ToolDetailPanel() {
  const sel = useChatStore(s => s.toolDetail);
  const closeToolDetail = useChatStore(s => s.closeToolDetail);
  const autoOpen = useChatStore(s => s.autoOpenToolDetail);
  const setAutoOpen = useChatStore(s => s.setAutoOpenToolDetail);
  // Narrow, shallow-compared slices of the selected message — never the
  // message itself: while it streams it is a new object on every token, and
  // the panel would re-render (and re-parse the selected output) per token.
  // Unchanged segments keep their identity across tokens, so these arrays
  // compare equal until a call or a response actually changes.
  const hasMessage = useChatStore(s => !!s.toolDetail && !!selectedMessage(s.messages, s.toolDetail.messageId));
  const isStreaming = useChatStore(s =>
    !!s.toolDetail && !!selectedMessage(s.messages, s.toolDetail.messageId)?.isStreaming);
  const toolCalls = useChatStore(useShallow(s => {
    const m = s.toolDetail && selectedMessage(s.messages, s.toolDetail.messageId);
    return m ? m.segments.filter(seg => seg.type === 'tool_call') : NO_SEGMENTS;
  }));
  const pos = sel ? toolCalls.findIndex(tc => (tc.toolIndex ?? 0) === sel.toolIndex) : -1;
  const call = pos >= 0 ? toolCalls[pos] : undefined;

  const responses = useChatStore(useShallow(s => {
    const td = s.toolDetail;
    const m = td && selectedMessage(s.messages, td.messageId);
    return m ? m.segments.filter(seg => seg.type === 'tool_resp' && (seg.toolIndex ?? 0) === td.toolIndex) : NO_SEGMENTS;
  }));
  const parsedList = useMemo(
    () => responses.map(r => parseToolResponse(r.responseText || r.content)),
    [responses],
  );

  const isPending = isStreaming && !!call && responses.length === 0;

  // Sub-agents this call started: their trajectories are the default view.
  const { traceId, trace, model: traceModel } = useToolTrace(
    sel?.messageId ?? '', sel?.toolIndex ?? -1, call?.traceId);
  const loadSubagentTrace = useChatStore(s => s.loadSubagentTrace);
  useEffect(() => {
    if (call?.traceId && !trace) void loadSubagentTrace(call.traceId, call.toolIndex ?? 0);
  }, [call?.traceId, call?.toolIndex, trace, loadSubagentTrace]);
  const [viewPref, setViewPref] = useState<'trace' | 'command' | null>(null);

  // Live elapsed while the step runs — from the segment's own startTime, so
  // it is correct even when the panel opens mid-run.
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    if (!isPending) return;
    const timer = setInterval(() => setNow(Date.now() / 1000), 250);
    return () => clearInterval(timer);
  }, [isPending]);

  // Follow mode: opening the running latest step means "watch the run";
  // opening an older one means "inspect that step". Decided in the store
  // together with the selection (openToolDetail): deciding it here in an
  // effect raced the advance below, which still saw the old `true` and
  // snapped every click on an older step back to the newest one.
  const follow = useChatStore(s => s.toolDetailFollow);
  const setFollow = useChatStore(s => s.setToolDetailFollow);
  const selKey = sel ? `${sel.messageId}:${sel.toolIndex}` : '';
  useEffect(() => {
    setViewPref(null);
  }, [selKey]);

  // A sub-agent named by the click (its line in the feed, its name in the
  // status bar): show it, on the trajectory tab.
  const focusRaw = useChatStore(s => s.subagentFocus);
  const focus = focusRaw && sel && focusRaw.messageId === sel.messageId
    && focusRaw.toolIndex === sel.toolIndex ? focusRaw : null;
  useEffect(() => {
    if (focus) setViewPref('trace');
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [focus?.n]);

  useEffect(() => {
    if (!follow || !sel || !isStreaming) return;
    const last = toolCalls[toolCalls.length - 1];
    if (last && (last.toolIndex ?? 0) !== sel.toolIndex) {
      // 'follow', not a click: an auto-opened panel stays auto-opened as it
      // advances, so closing it later still reads as "stop doing this".
      useChatStore.getState().openToolDetail(sel.messageId, last.toolIndex ?? 0, 'follow');
    }
  }, [follow, sel, isStreaming, toolCalls]);

  // Selection gone stale (message vanished from under us) — close.
  useEffect(() => {
    if (sel && (!hasMessage || !call)) closeToolDetail();
  }, [sel, hasMessage, call, closeToolDetail]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') closeToolDetail();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [closeToolDetail]);

  const goto = useCallback((i: number) => {
    if (!sel) return;
    const t = toolCalls[i];
    if (t) useChatStore.getState().openToolDetail(sel.messageId, t.toolIndex ?? 0);
  }, [sel, toolCalls]);

  const command = call ? (call.command || call.content) : '';

  // The command streams in character by character (tool_call_delta), so a long
  // heredoc — writing an HTML report, say — grows off the bottom of the box
  // while the viewport sits at line 1. Keep it pinned to the newest characters
  // until the user scrolls up — the chat area's hook and rules: the old
  // "within 40px of the bottom" check snapped every slow scroll-up back.
  const { ref: cmdRef } = useAutoScroll<HTMLPreElement>(command, selKey, isPending);

  // Switching steps reuses the same DOM node, so without this the output area
  // opens at the previous step's scroll offset.
  const outRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (outRef.current) outRef.current.scrollTop = 0;
  }, [selKey]);

  const { widthStyle, handleProps } = useResizablePanel({
    storageKey: 'dra-panel-width-tool',
    defaultWidth: 440,
    minWidth: 360,
    // Long commands (heredocs writing HTML) need real room; past this the
    // maximize toggle is the better answer.
    maxWidth: 900,
  });
  const [maximized, setMaximized] = useState(false);

  if (!sel || !hasMessage || !call) return null;

  const view = viewPref ?? (traceId ? 'trace' : 'command');

  const toolType = classifyCommand(command);
  const { label: summary, detail } = toolLabelParts(command, toolType, call.description);
  const config = TOOL_TYPE_CONFIG[toolType];
  const ToolIcon = TOOL_ICONS[toolType];

  const firstResp = responses[0];
  const exitCode = firstResp?.exitCode ?? parsedList[0]?.exitCode;
  const failed = !isPending && exitCode !== undefined && exitCode !== 0;

  let duration: number | undefined;
  if (isPending) {
    duration = Math.max(0, now - call.startTime);
  } else if (firstResp?.execTime !== undefined) {
    duration = firstResp.execTime;
  } else if (firstResp) {
    // Older rows carry no execTime: measure to the call's own response (the
    // next segment is usually a sibling call when the round ran in parallel).
    duration = Math.max(0, firstResp.startTime - call.startTime);
  }

  return (
    <div
      className={maximized
        ? 'fixed inset-0 z-40 w-full bg-page flex flex-col h-full'
        : `fixed inset-0 z-40 w-full bg-page flex flex-col h-full
           lg:relative lg:flex-shrink-0 lg:border-l lg:border-line`}
      style={maximized ? undefined : widthStyle}
    >
      {/* Drag-to-resize grab strip — desktop split-screen only */}
      {!maximized && <ResizeHandle {...handleProps} />}

      {/* Header: tool icon + narrative */}
      <div className="flex items-center gap-2 pl-4 pr-2 h-[52px] border-b border-line flex-shrink-0">
        <span className="relative flex items-center justify-center w-5 h-5 flex-shrink-0">
          {isPending ? (
            <LoaderIcon className="w-4 h-4 text-accent animate-spin-slow" />
          ) : (
            <ToolIcon className={`w-4 h-4 text-ink3`} />
          )}
        </span>
        {/* The model's description as the title, the rule label (exact
            query / host / tool) under it — see toolLabelParts. */}
        <div className="min-w-0 flex flex-col">
          <span className="text-sm font-semibold text-ink truncate" title={summary}>
            {summary}
          </span>
          {detail && (
            <span className="text-xs text-ink3 truncate" title={detail}>{detail}</span>
          )}
        </div>
        {failed && (
          <span className="flex-shrink-0 text-xs font-semibold text-bad">失败</span>
        )}
        <div className="ml-auto flex items-center gap-1 flex-shrink-0">
          <button
            onClick={() => setMaximized(m => !m)}
            className="icon-btn hidden lg:inline-flex"
            title={maximized ? '还原' : '最大化'}
          >
            {maximized ? <MinimizeIcon className="w-3.5 h-3.5" /> : <MaximizeIcon className="w-3.5 h-3.5" />}
          </button>
          <button
            onClick={closeToolDetail}
            className="icon-btn"
            title="关闭"
          >
            <XIcon className="w-4 h-4" />
          </button>
        </div>
      </div>

      {/* Step navigation + status */}
      <div className="flex items-center gap-1.5 px-3 py-2 border-b border-line flex-shrink-0 text-xs text-ink2">
        <button
          onClick={() => goto(pos - 1)}
          disabled={pos <= 0}
          className="w-6 h-6 flex items-center justify-center rounded hover:bg-wash disabled:opacity-30 disabled:pointer-events-none transition-colors"
          title="上一步"
          aria-label="上一步"
        >
          <ChevronRightIcon className="w-3.5 h-3.5 rotate-180" />
        </button>
        <span className="num select-none">步骤 {pos + 1}/{toolCalls.length}</span>
        <button
          onClick={() => goto(pos + 1)}
          disabled={pos >= toolCalls.length - 1}
          className="w-6 h-6 flex items-center justify-center rounded hover:bg-wash disabled:opacity-30 disabled:pointer-events-none transition-colors"
          title="下一步"
          aria-label="下一步"
        >
          <ChevronRightIcon className="w-3.5 h-3.5" />
        </button>
        <span className="text-ink4">·</span>
        <span>{config.label}</span>
        {duration !== undefined && duration > 0 && (
          <>
            <span className="text-ink4">·</span>
            <span className={`num ${isPending ? `text-accent` : ''}`}>
              {fmtDuration(duration)}
            </span>
          </>
        )}
        <span className="ml-auto flex items-center gap-2">
          {!isPending && exitCode !== undefined && (
            <span className={`font-semibold num ${exitCode === 0 ? 'text-ok' : 'text-bad'}`}>
              exit={exitCode}
            </span>
          )}
          {/* Only shown once auto-open is off — the way back in, since the
              opt-out gesture (closing an auto-opened panel) is invisible. */}
          {!autoOpen && (
            <button
              onClick={() => setAutoOpen(true)}
              className="flex items-center gap-1 px-1.5 py-0.5 rounded text-ink3 hover:text-ink2 transition-colors"
              title="任务开始时自动打开此面板"
            >
              <span className="w-1.5 h-1.5 rounded-full bg-line2" />
              自动弹出
            </button>
          )}
          {isStreaming && (
            <button
              onClick={() => {
                if (follow) { setFollow(false); return; }
                const last = toolCalls[toolCalls.length - 1];
                if (last) useChatStore.getState().openToolDetail(sel.messageId, last.toolIndex ?? 0, 'follow');
              }}
              className={`flex items-center gap-1 px-1.5 py-0.5 rounded transition-colors ${
                follow
                  ? 'text-ink bg-wash'
                  : 'text-ink3 hover:text-ink2'
              }`}
              title="自动跳到最新步骤"
            >
              <span className={`w-1.5 h-1.5 rounded-full ${follow ? 'bg-accent animate-pulse' : 'bg-line2'}`} />
              跟随最新
            </button>
          )}
        </span>
      </div>

      {traceId && (
        <div className="flex items-center gap-1 px-3 pt-2 flex-shrink-0 text-xs" role="tablist">
          {([['trace', '子代理过程'], ['command', '命令与输出']] as const).map(([v, label]) => (
            <button
              key={v}
              type="button"
              role="tab"
              aria-selected={view === v}
              onClick={() => setViewPref(v)}
              className={`px-2.5 h-7 rounded-md transition-colors ${
                view === v
                  ? 'bg-wash text-ink font-medium'
                  : 'text-ink2 hover:text-ink'
              }`}
            >
              {label}
            </button>
          ))}
        </div>
      )}

      {view === 'trace' ? (
        <div className="flex-1 min-h-0 p-3">
          <SubagentTraceView
            model={traceModel}
            trace={trace}
            resetKey={selKey}
            maximized={maximized}
            focus={focus}
            following={follow && isStreaming}
            onInspect={() => setFollow(false)}
          />
        </div>
      ) : (
      <div className="flex-1 min-h-0 flex flex-col gap-3 p-3">
        {/* Command — terminal style */}
        <div className="flex-shrink-0 rounded-xl overflow-hidden bg-wash">
          <div className="flex items-center justify-between pl-3.5 pr-1.5 pt-1.5">
            <span className="text-xs text-ink3">命令</span>
            <CopyButton text={command} light />
          </div>
          <pre
            ref={cmdRef}
            className={`m-0 px-3.5 pt-1 pb-3 overflow-y-auto scrollbar-thin text-xs leading-relaxed font-mono text-ink whitespace-pre-wrap break-words
                        ${maximized ? 'max-h-[45vh]' : 'max-h-[240px]'}`}
          >
            <span className="text-ink4 select-none">$ </span>
            {command}
          </pre>
        </div>

        {/* Output — parsed stdout/stderr, one scroll container */}
        <div ref={outRef} className="flex-1 min-h-0 overflow-y-auto">
          {isPending ? (
            <div className="h-full flex flex-col items-center justify-center gap-2 text-ink3">
              <LoaderIcon className={`w-6 h-6 animate-spin-slow text-accent`} />
              <span className="text-sm">正在执行…</span>
              <span className="text-xs">命令完成后输出会显示在这里</span>
            </div>
          ) : responses.length === 0 ? (
            <div className="h-full flex items-center justify-center text-sm text-ink3">
              没有返回输出
            </div>
          ) : (
            <div className="flex flex-col gap-2">
              {responses.map((resp, i) => {
                const p = parsedList[i];
                const respExit = resp.exitCode ?? p.exitCode;
                const isErr = respExit !== undefined && respExit !== 0;
                if (!p.parsed) {
                  return <OutputBlock key={i} label="输出" text={p.raw} tone={isErr ? 'error' : 'default'} />;
                }
                const hasStdout = p.stdout.trim() !== '';
                const hasStderr = p.stderr.trim() !== '';
                const images = resp.images ?? [];
                return (
                  <div key={i} className="flex flex-col gap-2">
                    {images.length > 0 && (
                      <div className="flex flex-col gap-1.5">
                        <span className="text-xs text-ink3">
                          Javis 看到的图片{images.length > 1 ? ` · ${images.length} 张` : ''}
                        </span>
                        {images.map(url => <LookImage key={url} url={url} />)}
                      </div>
                    )}
                    {hasStdout && <OutputBlock label="输出" text={p.stdout} tone="default" />}
                    {hasStderr && <OutputBlock label="错误输出 (stderr)" text={p.stderr} tone={isErr ? 'error' : 'warn'} />}
                    {!hasStdout && !hasStderr && (
                      <div className="px-3 py-4 rounded-lg border border-line text-center text-xs text-ink3">
                        命令无输出{respExit === 0 ? '，执行成功' : ''}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </div>
      </div>
      )}
    </div>
  );
}
