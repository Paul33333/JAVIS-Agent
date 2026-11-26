/** The live transcript: user messages, SSE events folded into segments, errors. */
import type { StateCreator } from 'zustand';
import type { ChatState } from './types';
import type { CompactionInfo, HumanRequest, MemoryWrite, Message, ModelRetryReason, ScheduleProposal, Segment, SSEEvent } from '../../types';
import { parseTokenUsage } from '../../types';
import { TURN_CLEARED, generateId } from './shared';
import { atEventTime, evNow, serverClockOffset } from './sse';

/** A tool call's parallel group: its first toolIndex and how many calls ran together. */
export interface ParallelInfo {
  group: number;
  size: number;
}

/** The answer being generated, as it was when the current model round began. */
export interface RoundCheckpoint {
  segments: Segment[];
  content: string;
}

/** The model call failed and is about to go again. */
export interface ModelRetryView {
  attempt: number;
  reason: ModelRetryReason;
  /** When the wait ends, epoch seconds on this client's clock. */
  retryAt: number;
}

export interface MessagesSlice {
  messages: Message[];
  /** What a retry of this round goes back to (`round_begin`): a reference, not
      a copy, since appending never changes an existing array or segment. Text
      of a new round can merge into the last segment, so a count would not do. */
  roundCheckpoint: RoundCheckpoint | null;
  modelRetry: ModelRetryView | null;
  /** This turn is waiting for the previous turn's workspace save (`workspace_wait`). */
  workspaceWait: boolean;
  /** Conversation whose last turn answered but still saves its workspace
      (`complete.workspace_saving`), until the `workspace` live event. */
  workspaceSaving: string | null;
  /** `kept`: attachments carried over from the turn this one replaces
      (name → chip URL), shown before the newly staged files. */
  addUserMessage: (content: string, kept?: Record<string, string>) => void;
  appendThinking: (text: string) => void;
  appendText: (text: string) => void;
  appendToolCallDelta: (index: number, content: string) => void;
  appendToolCall: (index: number, command: string, parallel?: ParallelInfo, description?: string) => void;
  /** A step's label (tool_call_desc) — before its command when the model
      wrote it first, so it may open the step's row itself. */
  setToolCallDescription: (index: number, description: string) => void;
  appendToolResp: (index: number, response: string, exitCode: number, execTime?: number,
                   extra?: { memory?: MemoryWrite; images?: string[]; scheduleProposal?: ScheduleProposal }) => void;
  handleSSEEvent: (event: SSEEvent) => void;
  /** Apply the streamed tokens held for the next frame (see handleSSEEvent). */
  flushTokens: () => void;
  dispatchSSEEvent: (event: SSEEvent) => void;
  setError: (error: string) => void;
}

/**
 * Streamed tokens (thinking / answer text / tool-command characters) waiting
 * for the next frame. Each store update copies the turn's segment list and
 * runs every subscriber, and a model can stream far more chunks per second
 * than the screen shows frames: consecutive tokens of one kind are merged and
 * applied once per animation frame. Any other event applies them first, so
 * the order of segments never changes. Each run keeps the conversation it
 * arrived for and the server time of its first token (a segment it opens is
 * dated by that, as a replay after re-attach needs).
 */
interface TokenRun {
  conversationId: string | null;
  type: 'thinking' | 'text' | 'tool_call_delta';
  index?: number;
  content: string;
  ts: unknown;
}
let tokenRuns: TokenRun[] = [];
let tokenFlush: { cancel: () => void } | null = null;

/** Without requestAnimationFrame (tests, SSR) tokens apply at once, as before. */
function canDeferTokens(): boolean {
  return typeof requestAnimationFrame === 'function';
}

function scheduleTokenFlush(flush: () => void) {
  if (tokenFlush) return;
  // A hidden tab gets no animation frames; a timer still applies the tokens
  // (throttled by the browser, which is fine — nothing is painted anyway).
  if (typeof document !== 'undefined' && document.visibilityState === 'hidden') {
    const t = setTimeout(flush, 100);
    tokenFlush = { cancel: () => clearTimeout(t) };
  } else {
    const f = requestAnimationFrame(flush);
    tokenFlush = { cancel: () => cancelAnimationFrame(f) };
  }
}

export const createMessagesSlice: StateCreator<ChatState, [], [], MessagesSlice> = (set, get) => ({
  messages: [],
  roundCheckpoint: null,
  modelRetry: null,
  workspaceWait: false,
  workspaceSaving: null,

  addUserMessage: (content: string, kept?: Record<string, string>) => {
    // Record attachment names on the user message (empty URLs — just labels)
    // so uploads stay visible in the transcript. Read pendingFiles here:
    // startStream clears them right after. Harmless for prior_files, which is
    // accumulated from assistant messages only.
    const attachments: Record<string, string> = { ...kept };
    for (const f of get().pendingFiles) attachments[f.name] = '';
    // Skills picked in the composer ride the user message: startStream sends
    // them from here, so a retry replays exactly what this turn asked for.
    const skills = get().pendingSkills;
    const msg: Message = {
      id: generateId(),
      role: 'user',
      content,
      segments: [],
      filesUrl: attachments,
      picsUrl: [],
      isStreaming: false,
      ...(skills.length ? { skills: [...skills] } : {}),
      createdAt: Date.now(),
    };
    set(state => ({ messages: [...state.messages, msg] }));
  },

  appendThinking: (text: string) => {
    set(state => {
      const msgs = [...state.messages];
      const last = msgs[msgs.length - 1];
      if (!last || last.role !== 'assistant') {
        const newMsg: Message = {
          id: generateId(),
          role: 'assistant',
          content: '',
          segments: [{ type: 'think', content: text, startTime: evNow() }],
          filesUrl: {},
          picsUrl: [],
          isStreaming: true,
        };
        return { messages: [...msgs, newMsg] };
      }
      const segs = [...last.segments];
      const lastSeg = segs[segs.length - 1];
      if (lastSeg && lastSeg.type === 'think') {
        segs[segs.length - 1] = { ...lastSeg, content: lastSeg.content + text };
      } else {
        segs.push({ type: 'think', content: text, startTime: evNow() });
      }
      msgs[msgs.length - 1] = { ...last, segments: segs };
      return { messages: msgs };
    });
  },

  appendText: (text: string) => {
    set(state => {
      const msgs = [...state.messages];
      const last = msgs[msgs.length - 1];
      if (!last || last.role !== 'assistant') {
        const newMsg: Message = {
          id: generateId(),
          role: 'assistant',
          content: text,
          segments: [{ type: 'answer', content: text, startTime: evNow() }],
          filesUrl: {},
          picsUrl: [],
          isStreaming: true,
        };
        return { messages: [...msgs, newMsg] };
      }
      const segs = [...last.segments];
      const lastSeg = segs[segs.length - 1];
      if (lastSeg && lastSeg.type === 'answer') {
        segs[segs.length - 1] = { ...lastSeg, content: lastSeg.content + text };
      } else if (text.trim()) {
        segs.push({ type: 'answer', content: text, startTime: evNow() });
      }
      // else: whitespace-only text never OPENS an answer segment. Qwen behind
      // vLLM streams a bare "\n" between the tool calls of one response; as a
      // segment it split the feed (the 执行过程 box ends at the last answer, so
      // it cut a parallel group in two). A real narration's leading newlines
      // are all that is lost — markdown drops them anyway.
      msgs[msgs.length - 1] = { ...last, content: last.content + text, segments: segs };
      return { messages: msgs };
    });
  },

  appendToolCallDelta: (index: number, content: string) => {
    set(state => {
      const msgs = [...state.messages];
      const last = msgs[msgs.length - 1];
      if (!last || last.role !== 'assistant') {
        const newMsg: Message = {
          id: generateId(),
          role: 'assistant',
          content: '',
          segments: [{ type: 'tool_call', content, startTime: evNow(), toolIndex: index, command: content }],
          filesUrl: {},
          picsUrl: [],
          isStreaming: true,
        };
        return { messages: [...msgs, newMsg] };
      }
      const segs = [...last.segments];
      const lastSeg = segs[segs.length - 1];
      if (lastSeg && lastSeg.type === 'tool_call' && lastSeg.toolIndex === index) {
        segs[segs.length - 1] = {
          ...lastSeg,
          content: lastSeg.content + content,
          command: (lastSeg.command || '') + content,
        };
      } else {
        segs.push({ type: 'tool_call', content, startTime: evNow(), toolIndex: index, command: content });
      }
      msgs[msgs.length - 1] = { ...last, segments: segs };
      return { messages: msgs };
    });
  },

  setToolCallDescription: (index: number, description: string) => {
    if (!description) return;
    set(state => {
      const msgs = [...state.messages];
      const last = msgs[msgs.length - 1];
      const seg: Segment = { type: 'tool_call', content: '', startTime: evNow(), toolIndex: index, command: '', description };
      if (!last || last.role !== 'assistant') {
        msgs.push({ id: generateId(), role: 'assistant', content: '', segments: [seg],
                    filesUrl: {}, picsUrl: [], isStreaming: true });
        return { messages: msgs };
      }
      const segs = [...last.segments];
      let i = segs.length - 1;
      while (i >= 0 && !(segs[i].type === 'tool_call' && segs[i].toolIndex === index)) i--;
      if (i >= 0) segs[i] = { ...segs[i], description };
      else segs.push(seg);
      msgs[msgs.length - 1] = { ...last, segments: segs };
      return { messages: msgs };
    });
  },

  appendToolCall: (index: number, command: string, parallel?: ParallelInfo, description?: string) => {
    const par = {
      ...(parallel ? { parallelGroup: parallel.group, parallelSize: parallel.size } : {}),
      // The final event is authoritative; without one a streamed label stays.
      ...(description ? { description } : {}),
    };
    set(state => {
      const msgs = [...state.messages];
      const last = msgs[msgs.length - 1];
      if (!last || last.role !== 'assistant') {
        const newMsg: Message = {
          id: generateId(),
          role: 'assistant',
          content: '',
          segments: [{ type: 'tool_call', content: command, startTime: evNow(), toolIndex: index, command, ...par }],
          filesUrl: {},
          picsUrl: [],
          isStreaming: true,
        };
        return { messages: [...msgs, newMsg] };
      }
      const segs = [...last.segments];
      // Replace existing delta-built segment with parsed command, or append new
      let replaced = false;
      for (let i = segs.length - 1; i >= 0; i--) {
        if (segs[i].type === 'tool_call' && segs[i].toolIndex === index) {
          segs[i] = { ...segs[i], content: command, command, ...par };
          replaced = true;
          break;
        }
      }
      if (!replaced) {
        segs.push({ type: 'tool_call', content: command, startTime: evNow(), toolIndex: index, command, ...par });
      }
      msgs[msgs.length - 1] = { ...last, segments: segs };
      return { messages: msgs };
    });
  },

  appendToolResp: (index: number, response: string, exitCode: number, execTime?: number,
                   resp?: { memory?: MemoryWrite; images?: string[]; scheduleProposal?: ScheduleProposal }) => {
    const extra = {
      ...(resp?.memory ? { memory: resp.memory } : {}),
      ...(resp?.scheduleProposal ? { scheduleProposal: resp.scheduleProposal } : {}),
      ...(resp?.images?.length ? { images: resp.images } : {}),
    };
    set(state => {
      const msgs = [...state.messages];
      const last = msgs[msgs.length - 1];
      if (!last || last.role !== 'assistant') {
        const newMsg: Message = {
          id: generateId(),
          role: 'assistant',
          content: '',
          segments: [{ type: 'tool_resp', content: response, startTime: evNow(), toolIndex: index, responseText: response, exitCode, execTime, ...extra }],
          filesUrl: {},
          picsUrl: [],
          isStreaming: true,
        };
        return { messages: [...msgs, newMsg] };
      }
      const segs = [...last.segments];
      segs.push({ type: 'tool_resp', content: response, startTime: evNow(), toolIndex: index, responseText: response, exitCode, execTime, ...extra });
      msgs[msgs.length - 1] = { ...last, segments: segs };
      return { messages: msgs };
    });
  },

  handleSSEEvent: (event: SSEEvent) => {
    const ts = (event as { ts?: unknown }).ts;
    if ((event.type === 'thinking' || event.type === 'text' || event.type === 'tool_call_delta')
        && canDeferTokens()) {
      const conversationId = get().currentConversationId;
      const index = event.type === 'tool_call_delta' ? event.index : undefined;
      const tail = tokenRuns[tokenRuns.length - 1];
      if (tail && tail.type === event.type && tail.index === index && tail.conversationId === conversationId) {
        tail.content += event.content;
      } else {
        tokenRuns.push({ conversationId, type: event.type, index, content: event.content, ts });
      }
      scheduleTokenFlush(() => get().flushTokens());
      return;
    }
    get().flushTokens();
    atEventTime(ts, () => get().dispatchSSEEvent(event));
  },

  flushTokens: () => {
    tokenFlush?.cancel();
    tokenFlush = null;
    if (tokenRuns.length === 0) return;
    const runs = tokenRuns;
    tokenRuns = [];
    // Several runs apply in one go: React renders them as one update.
    for (const run of runs) {
      // Tokens of a conversation the user has since left are dropped (the
      // run is replayed from the server when they come back).
      if (run.conversationId !== get().currentConversationId) continue;
      const event = (run.type === 'tool_call_delta'
        ? { type: run.type, index: run.index, content: run.content }
        : { type: run.type, content: run.content }) as SSEEvent;
      atEventTime(run.ts, () => get().dispatchSSEEvent(event));
    }
  },

  dispatchSSEEvent: (event: SSEEvent) => {
    // The model is answering again: the retry notice has done its job.
    if (get().modelRetry && (event.type === 'thinking' || event.type === 'text'
        || event.type === 'tool_call_delta' || event.type === 'tool_call')) {
      set({ modelRetry: null });
    }
    // Anything after the wait notice means the turn got going.
    if (get().workspaceWait && event.type !== 'workspace_wait') set({ workspaceWait: false });
    if (event.type === 'workspace_wait') {
      set({ workspaceWait: !event.done });
    } else if (event.type === 'round_begin') {
      set(state => {
        const last = state.messages[state.messages.length - 1];
        return {
          roundCheckpoint: last?.role === 'assistant' ? { segments: last.segments, content: last.content } : null,
        };
      });
    } else if (event.type === 'model_retry') {
      set(state => {
        const msgs = [...state.messages];
        const last = msgs[msgs.length - 1];
        const back = state.roundCheckpoint;
        if (back && last?.role === 'assistant') {
          msgs[msgs.length - 1] = { ...last, segments: back.segments, content: back.content };
        }
        return {
          messages: msgs,
          modelRetry: { attempt: event.attempt, reason: event.reason, retryAt: evNow() + event.delay },
        };
      });
    } else if (event.type === 'thinking') {
      get().appendThinking(event.content);
    } else if (event.type === 'text') {
      get().appendText(event.content);
    } else if (event.type === 'tool_call_delta') {
      get().appendToolCallDelta(event.index, event.content);
      get().maybeAutoOpenToolDetail(event.index);
    } else if (event.type === 'tool_call_desc') {
      get().setToolCallDescription(event.index, event.description);
      get().maybeAutoOpenToolDetail(event.index);
    } else if (event.type === 'tool_call') {
      get().appendToolCall(event.index, event.command,
        event.parallel_group != null && event.parallel_size != null && event.parallel_size > 1
          ? { group: event.parallel_group, size: event.parallel_size } : undefined,
        event.description);
      get().maybeAutoOpenToolDetail(event.index);
    } else if (event.type === 'tool_resp') {
      get().appendToolResp(event.index, event.response, event.exit_code, event.exec_time,
                           { memory: event.memory, images: event.images,
                             scheduleProposal: event.schedule_proposal });
    } else if (event.type === 'plan_update') {
      // Upsert: a message carries at most one plan segment (the latest TODO.md).
      // MessageBubble pulls it out of the flow and renders it as a PlanCard.
      set(state => {
        const msgs = [...state.messages];
        const last = msgs[msgs.length - 1];
        if (!last || last.role !== 'assistant') return {};
        const segs = [...last.segments];
        const planIdx = segs.findIndex(s => s.type === 'plan');
        if (planIdx >= 0) {
          segs[planIdx] = { ...segs[planIdx], content: event.content };
        } else {
          segs.push({ type: 'plan', content: event.content, startTime: evNow() });
        }
        msgs[msgs.length - 1] = { ...last, segments: segs };
        return { messages: msgs };
      });
    } else if (event.type === 'context_compacted') {
      // Divider in the activity feed (persisted server-side as the same
      // segment, so it survives a refresh). The live event carries the note
      // TEXT — expanding it needs no round trip; the persisted segment keeps
      // the stats + compaction_id instead and the text is fetched on demand.
      const info: CompactionInfo = {
        mode: event.mode, rounds: event.rounds, before: event.before,
        after: event.after, tail_rounds: event.tail_rounds,
        compaction_id: event.compaction_id ?? null, note: event.note,
        note_chars: event.note_chars ?? event.note?.length,
        error: event.error ?? null, model: event.model,
      };
      set(state => {
        const msgs = [...state.messages];
        const last = msgs[msgs.length - 1];
        if (!last || last.role !== 'assistant') return {};
        msgs[msgs.length - 1] = {
          ...last,
          segments: [...last.segments, {
            type: 'compaction',
            content: JSON.stringify(info),
            startTime: evNow(),
          }],
        };
        return { messages: msgs };
      });
    } else if (event.type === 'desktop_stream') {
      // The computer-use desktop started its view-only VNC stream. Auto-open
      // the 旁观 window — that is the point of the feature. If a FilePreview
      // is open it keeps the slot (render priority); the desktop window
      // appears when the preview closes. The URL is a live credential: it
      // stays in this transient state only, never in messages/segments.
      // Auto-open once per stream (a closed window stays closed for the rest
      // of the turn — the 桌面 button reopens it), and only on wide screens:
      // below lg the panel is a full-screen overlay that would hijack the
      // whole chat, the same reason the tool panel never auto-opens there.
      set(state => {
        const fresh = state.desktopStreamUrl !== event.url;
        const wide = typeof window === 'undefined' || window.innerWidth >= 1024;
        return {
          desktopStreamUrl: event.url,
          desktopOpen: fresh ? wide : state.desktopOpen,
        };
      });
    } else if (event.type === 'human_request') {
      // The agent is waiting for the USER — a desktop hand-off or a dra-ask
      // question. The tool call is parked until this is answered.
      if (event.active) {
        const kind: HumanRequest['kind'] =
          event.kind === 'desktop' ? 'desktop' : 'question';
        const req: HumanRequest = {
          requestId: event.request_id || '',
          kind,
          prompt: event.prompt || '',
          options: event.options || [],
          timeout: event.timeout || 0,
          defaultAnswer: event.default || '',
          // server start time → client clock, so a refresh keeps the countdown
          startedAt: event.started_at ? (event.started_at + serverClockOffset()) * 1000 : Date.now(),
          toJavis: event.to === 'javis',
        };
        if (kind === 'desktop') {
          // A call to action: open the desktop window regardless of width
          // (the user must act there) and over any lower-priority panel.
          set({
            humanRequest: req,
            humanRequestError: null,
            desktopOpen: true,
            previewFile: null,
            takeoverError: null,
          });
        } else {
          // The question card lives above the composer. Below lg the side
          // panels are full-screen overlays that would hide it — close them;
          // on wide screens they sit beside the chat and can stay.
          const narrow = typeof window !== 'undefined' && window.innerWidth < 1024;
          set({
            humanRequest: req,
            humanRequestError: null,
            ...(narrow ? {
              previewFile: null,
              desktopOpen: false,
              workspaceOpen: false,
              toolDetail: null,
              toolDetailAuto: false,
            } : {}),
          });
        }
      } else {
        set({ humanRequest: null, humanRequestError: null });
      }
    } else if (event.type === 'desktop_takeover') {
      // Server truth about the human takeover. An end we didn't ask for (the
      // server's auto-release cap, or a release from another tab) must drop
      // our control URL, or the iframe keeps driving the mouse while the
      // agent drives it too.
      set(state => ({
        takeoverActive: event.active,
        desktopControlUrl: event.active ? state.desktopControlUrl : null,
      }));
    } else if (event.type === 'workspace_update') {
      // Live sandbox tree for the workspace panel — one event per tool round,
      // only when the tree actually changed.
      set({ workspace: { files: event.files, files_truncated: event.files_truncated, files_total: event.files_total, files_size: event.files_size } });
    } else if (event.type === 'user_steer') {
      // The mid-run message is in the agent's context now: show it where it
      // landed in the activity feed, and drop it from the pending list.
      set(state => {
        const msgs = [...state.messages];
        const last = msgs[msgs.length - 1];
        const pendingSteers = state.pendingSteers.filter(p => p.id !== event.steer_id);
        if (!last || last.role !== 'assistant') return { pendingSteers };
        if (last.segments.some(s => s.type === 'steer' && s.steerId === event.steer_id)) {
          return { pendingSteers };  // replayed after a re-attach
        }
        msgs[msgs.length - 1] = {
          ...last,
          segments: [...last.segments, {
            type: 'steer', content: event.text, startTime: evNow(), steerId: event.steer_id,
            ...(event.sender ? { sender: event.sender } : {}),
          }],
        };
        return { messages: msgs, pendingSteers };
      });
    } else if (event.type === 'context_usage') {
      set({ contextUsage: {
        tokens: event.tokens, window: event.window, threshold: event.threshold, compactions: event.compactions,
      } });
    } else if (event.type === 'bg_agent') {
      set(state => ({
        bgAgents: {
          ...state.bgAgents,
          [event.name]: {
            name: event.name, status: event.status, startedAt: event.started_at,
            finishedAt: event.finished_at, toolCalls: event.tool_calls, runs: event.runs,
            toolIndex: event.tool_index ?? null,
          },
        },
      }));
    } else if (event.type === 'subagent_trace') {
      // A sub-agent's new steps. Kept beside the transcript (traceSlice), not
      // in the segments: a model retry restores an older segment list, and
      // the row finds its trace through traceByTool until `complete` brings
      // the segment's own traceId.
      const last = get().messages[get().messages.length - 1];
      get().ingestSubagentTrace(last && last.role === 'assistant' ? last.id : null,
        event.trace_id, event.tool_index, event.events);
    } else if (event.type === 'bg_agent_notice') {
      set(state => {
        const msgs = [...state.messages];
        const last = msgs[msgs.length - 1];
        if (!last || last.role !== 'assistant') return {};
        const { name, status, tool_calls, elapsed, work_dir, runs, tool_index } = event;
        msgs[msgs.length - 1] = {
          ...last,
          segments: [...last.segments, {
            type: 'notice', startTime: evNow(),
            content: JSON.stringify({ name, status, tool_calls, elapsed, work_dir, runs, tool_index }),
          }],
        };
        return { messages: msgs };
      });
    } else if (event.type === 'steer_unapplied') {
      const ids = new Set(event.items.map(i => i.steer_id));
      set(state => ({ pendingSteers: state.pendingSteers.filter(p => !ids.has(p.id)) }));
      get().restoreUnappliedSteers(event.items.map(i => i.text));
    } else if (event.type === 'complete') {
      get().restoreUnappliedSteers();
      set(state => {
        const msgs = [...state.messages];
        const last = msgs[msgs.length - 1];
        if (last && last.role === 'assistant') {
          const mergedFiles = { ...state.files, ...event.files_url };
          // ok === false: the turn failed. Its `answer` is only the last
          // intermediate narration — keep it visible, but flagged, so the
          // retry button shows and history building skips it.
          const failed = event.ok === false;
          msgs[msgs.length - 1] = {
            ...last,
            error: failed ? (last.error || event.error || '本轮执行失败') : last.error,
            content: event.answer,
            segments: event.segments,
            filesUrl: event.files_url,
            picsUrl: event.pics_url,
            isStreaming: false,
            searchCount: event.search_count,
            processingTime: event.processing_time,
            tokenUsage: parseTokenUsage(event.token_usage),
            // The row was written just before `complete` was forwarded.
            createdAt: last.createdAt ?? Date.now(),
          };
          // The tool panel the turn opened by itself (still showing this
          // turn's steps, never clicked) gives the answer its width back. It
          // used to stay open on the last step, so the answer was read in a
          // column ~200px narrower, and closing it by hand — the natural
          // move — was the opt-out gesture that ended auto-open for good
          // (2026-11-12). Not an opt-out here: the pref is untouched. A
          // failed turn keeps it: the last step is where to look then.
          const giveBackPanel = !failed && state.toolDetailAuto && state.toolDetail?.messageId === last.id;
          // Turn over → the desktop sandbox is killed with it, so the stream
          // (and its password) is dead — drop both.
          return {
            messages: msgs, isStreaming: false, files: mergedFiles,
            abortController: null, ...TURN_CLEARED,
            workspaceSaving: event.workspace_saving ? state.currentConversationId : null,
            ...(giveBackPanel ? { toolDetail: null, toolDetailAuto: false, toolDetailFollow: false } : {}),
          };
        }
        return {
          isStreaming: false, abortController: null, ...TURN_CLEARED,
        };
      });

      // Sidebar title is derived server-side when the user message is persisted
      // (db.set_title_if_empty) — the client used to PATCH it here, so a refresh
      // or closed tab before `complete` left the conversation titled "" forever.
      const { currentConversationId } = get();
      if (currentConversationId) {
        // Watched it finish — not an unread result. A hidden tab marks it
        // when it becomes visible again (Sidebar).
        if (document.visibilityState === 'visible') get().markSeen(currentConversationId);
        get().fetchConversations();
      }
    } else if (event.type === 'error') {
      get().setError(event.message);
      const { currentConversationId } = get();
      if (currentConversationId && document.visibilityState === 'visible') get().markSeen(currentConversationId);
    }
  },

  setError: (error: string) => {
    get().restoreUnappliedSteers();
    set(state => {
      const msgs = [...state.messages];
      const last = msgs[msgs.length - 1];
      if (last && last.role === 'assistant') {
        msgs[msgs.length - 1] = { ...last, isStreaming: false, error, createdAt: last.createdAt ?? Date.now() };
      } else {
        // No assistant message yet (failure before the first token). Without
        // this the error would be dropped and the user would see nothing at all.
        msgs.push({
          id: generateId(),
          role: 'assistant',
          content: '',
          segments: [],
          filesUrl: {},
          picsUrl: [],
          isStreaming: false,
          error,
          createdAt: Date.now(),
        });
      }
      return {
        messages: msgs, isStreaming: false, abortController: null, ...TURN_CLEARED,
      };
    });
  },
});
