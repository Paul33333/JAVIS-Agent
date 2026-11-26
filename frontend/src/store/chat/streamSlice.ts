/** A turn's lifecycle: send (upload → draft adoption → run), re-attach, recovery polling, stop, retry. */
import type { StateCreator } from 'zustand';
import type { ChatState } from './types';
import type { ComposerEdit } from './uiSlice';
import type { Message, ModelInfo, ModelInfoResponse, SandboxBackend, Segment, WorkspaceOpener } from '../../types';
import { parseTokenUsage } from '../../types';
import { composerKey, saveDraftNow } from './composerDrafts';
import { adoptDraft } from './conversationsSlice';
import { buildHistory } from './messageUtils';
import { TURN_CLEARED, apiHeaders, generateId, handleAuthFailure, sleep } from './shared';
import { readSSE } from './sse';

const THINKING_EFFORT_KEY = 'dra-thinking-effort';

/** The user's last pick, persisted per browser. Raw on purpose: whether it
    applies depends on the selected model (see effectiveEffort). */
function readThinkingEffort(): string {
  try { return localStorage.getItem(THINKING_EFFORT_KEY) || ''; } catch { return ''; }
}

/** The reasoning level a turn on `model` actually runs at: the user's pick if
    that model offers it, else the model's default. Undefined for a model
    without the knob — then nothing is sent and no badge is shown. */
export function effectiveEffort(models: ModelInfo[], model: string, picked: string): string | undefined {
  const info = models.find(m => m.name === model);
  if (!info || info.reasoning_efforts.length === 0) return undefined;
  if (info.reasoning_efforts.includes(picked)) return picked;
  return info.default_reasoning_effort ?? info.reasoning_efforts[0];
}

export interface StreamSlice {
  isStreaming: boolean;
  /** Bumped whenever the user sends something into the transcript (a
      question, a retry, a mid-run message): the transcript then follows the
      newest output again, wherever the user had scrolled to. */
  followLatestTick: number;
  /** What this deployment offers (GET /api/model-info); empty until loaded. */
  models: ModelInfo[];
  /** '' until /model-info answers — the backend then uses its default. */
  selectedModel: string;
  /** Where the code sandbox runs (GET /api/model-info); 'e2b' until known,
      which is also what an older backend means. */
  sandboxBackend: SandboxBackend;
  /** Docker backend only: the host directory of the conversations'
      workspaces (`<root>/<conversation id>`). */
  workspaceRoot: string | null;
  /** Docker backend only: the backend's machine has a file manager that
      can show a workspace directory (macOS Finder / a Linux desktop). */
  workspaceOpener: WorkspaceOpener | null;
  /** The user's reasoning-depth pick (top-level reasoning_effort API param);
      effectiveEffort() maps it onto the selected model. */
  thinkingEffort: string;
  files: Record<string, string>;
  pendingFiles: File[];
  /** Skills picked in the composer for the next message (names). */
  pendingSkills: string[];
  uploadedFileNames: string[];
  abortController: AbortController | null;
  /** file_name list sent with the last startStream — reused on retry so the
      re-run still sees the uploaded files */
  lastSentFileNames: string[] | null;
  /** Files whose upload failed with the last send — a retry uploads them
      again (they belong to that turn; lastSentFileNames has nothing for it) */
  retryFiles: File[];
  /** The last send replaced the conversation's last turn (编辑) — a retry
      replaces it again, so a failure before the server saw it still
      replaces rather than appends. */
  lastReplace: TurnReplace | null;
  isRecovering: boolean;
  recoveryTimer: ReturnType<typeof setInterval> | null;
  setModel: (model: string) => void;
  setThinkingEffort: (effort: string) => void;
  loadModelInfo: () => Promise<void>;
  setPendingFiles: (files: File[]) => void;
  setPendingSkills: (names: string[]) => void;
  startStream: (question: string, history: { role: string; content: string }[], model: string,
                opts?: { retry?: boolean; replace?: TurnReplace }) => Promise<void>;
  /** Send `content` in place of the last turn (编辑 on its question). False,
      sending nothing, when `edit` is not about the last turn any more. */
  replaceLastTurn: (content: string, model: string, edit: ComposerEdit) => boolean;
  resumeRun: (convId: string, after: number) => Promise<void>;
  startRecovery: (convId: string) => void;
  detachStream: () => void;
  stopRecovery: () => void;
  stopStream: () => void;
  retryLastTurn: () => Promise<void>;
}

/** What /DeepResearchAgent needs to replace the last turn. */
export interface TurnReplace {
  /** The replaced question as it was sent (replace_question). */
  original: string;
  /** Its attachments to send again, by the names the user sees (keep_files). */
  keepFiles: string[];
  /** It failed, so the server may never have stored it: then the new
      question is simply inserted instead of refused (sent as retry). */
  failed: boolean;
}

export const createStreamSlice: StateCreator<ChatState, [], [], StreamSlice> = (set, get) => ({
  isStreaming: false,
  followLatestTick: 0,
  models: [],
  selectedModel: '',
  sandboxBackend: 'e2b',
  workspaceRoot: null,
  workspaceOpener: null,
  thinkingEffort: readThinkingEffort(),
  files: {},
  pendingFiles: [],
  pendingSkills: [],
  uploadedFileNames: [],
  abortController: null,
  lastSentFileNames: null,
  retryFiles: [],
  lastReplace: null,
  isRecovering: false,
  recoveryTimer: null as ReturnType<typeof setInterval> | null,

  setModel: (model: string) => {
    set({ selectedModel: model });
  },

  setThinkingEffort: (effort: string) => {
    set({ thinkingEffort: effort });
    try { localStorage.setItem(THINKING_EFFORT_KEY, effort); } catch { /* non-fatal */ }
  },

  loadModelInfo: async () => {
    try {
      const res = await fetch('/api/model-info', { headers: apiHeaders() });
      if (handleAuthFailure(res) || !res.ok) return;
      const data: ModelInfoResponse = await res.json();
      const names = data.models.map(m => m.name);
      // Keep a still-offered pick; otherwise the deployment's default.
      set(s => ({
        models: data.models,
        selectedModel: names.includes(s.selectedModel) ? s.selectedModel : data.default_model,
        sandboxBackend: data.sandbox_backend === 'docker' ? 'docker' : 'e2b',
        workspaceRoot: data.sandbox_backend === 'docker' ? data.workspace_root ?? null : null,
        workspaceOpener: data.sandbox_backend === 'docker'
          && (data.workspace_opener === 'finder' || data.workspace_opener === 'files')
          ? data.workspace_opener : null,
      }));
    } catch { /* offline: the backend default model still answers */ }
  },

  setPendingFiles: (files: File[]) => {
    set({ pendingFiles: files });
  },

  setPendingSkills: (names: string[]) => {
    set({ pendingSkills: names });
  },

  startStream: async (question, history, model, opts) => {
    const controller = new AbortController();
    get().stopRecovery(); // Cancel any active recovery before new stream
    const { pendingFiles, files: priorFiles, currentConversationId } = get();
    const isRetry = !!opts?.retry;
    const replace = isRetry ? get().lastReplace : opts?.replace ?? null;
    // The turn's skills live on its user message (addUserMessage / the DB
    // row) — for a retry too, so the replay picks the same skills.
    const skills = [...get().messages].reverse().find(m => m.role === 'user')?.skills;

    // A draft has no conversation yet: it is created after the upload
    // (adoptDraft), so a failed upload or a user who leaves meanwhile never
    // leaves an empty conversation behind.
    let convId = currentConversationId;
    // A new turn brings an archived conversation back to the list — the
    // server does the same when it persists the question.
    if (convId && get().conversations.some(c => c.id === convId && c.archived)) {
      set(state => ({
        conversations: state.conversations.map(c => (c.id === convId ? { ...c, archived: false, archived_at: null } : c)),
      }));
    }

    // Placeholder for the answer being generated. It must exist *before* any
    // await: setError() and the SSE `error` event attach to the trailing
    // assistant message, so without it every failure that happens before the
    // first token (backend down, 401, model API error) is invisible.
    const placeholder: Message = {
      id: generateId(),
      role: 'assistant',
      content: '',
      segments: [],
      filesUrl: {},
      picsUrl: [],
      isStreaming: true,
    };
    set(state => ({
      messages: [...state.messages, placeholder],
      isStreaming: true,
      followLatestTick: state.followLatestTick + 1,
      abortController: controller,
      // A retry re-runs the previous question; files staged for the *next*
      // message must survive it untouched.
      pendingFiles: isRetry ? state.pendingFiles : [],
      pendingSkills: isRetry ? state.pendingSkills : [],
      lastReplace: replace,
      // Each turn gets one shot at auto-opening the tool panel.
      autoOpenedThisTurn: false,
    }));

    // Until its conversation exists, a draft's question is nowhere else: a
    // failed upload or create, or leaving meanwhile, must not lose it, so it
    // stays saved (adoptDraft removes it) and comes back with the draft.
    const userId = get().currentUser?.id;
    if (!convId && !isRetry && userId) {
      saveDraftNow(userId, composerKey(get()), { text: question, skills: skills ?? [] });
    }

    // Upload pending files first. A retry reuses the names from the failed
    // run — unless that run's upload itself failed, in which case its files
    // are uploaded again (retryFiles).
    const retryFiles = get().retryFiles;
    const toUpload = isRetry ? retryFiles : pendingFiles;
    let file_name: string[] | undefined;
    let file_urls: Record<string, string> | undefined;
    // Never let a failed upload leave the *previous* turn's names behind for
    // a retry to resend.
    if (!isRetry || retryFiles.length > 0) set({ lastSentFileNames: null });
    if (isRetry && retryFiles.length === 0) {
      file_name = get().lastSentFileNames ?? undefined;
    } else if (toUpload.length > 0) {
      const uploadFailed = () => set({ retryFiles: toUpload });
      try {
        const formData = new FormData();
        toUpload.forEach(f => formData.append('files', f));
        const uploadRes = await fetch('/api/upload', {
          method: 'POST',
          headers: apiHeaders(),
          body: formData,
          signal: controller.signal,
        });
        if (handleAuthFailure(uploadRes)) return;
        if (uploadRes.ok) {
          const data = await uploadRes.json();
          file_name = data.files;
          // Image uploads carry preview URLs ({prefixed_name: oss_url}):
          // sent to the backend so the persisted user row keeps them, and
          // applied to the just-added user message so thumbnails render
          // immediately (after a reload the same URLs come back from the DB).
          const urls = (data.urls || {}) as Record<string, string>;
          if (Object.keys(urls).length > 0) {
            file_urls = urls;
            const strip = (n: string) => n.replace(/^[0-9a-f]{8}_/, '');
            set(state => {
              const msgs = [...state.messages];
              for (let i = msgs.length - 1; i >= 0; i--) {
                if (msgs[i].role === 'user') {
                  const fu = { ...msgs[i].filesUrl };
                  for (const [k, v] of Object.entries(urls)) {
                    const name = strip(k);
                    if (name in fu) fu[name] = v;
                  }
                  msgs[i] = { ...msgs[i], filesUrl: fu };
                  break;
                }
              }
              return { messages: msgs };
            });
          }
          const currentNames = get().uploadedFileNames;
          const newNames = (data.files as string[]).filter(
            (name: string) => !currentNames.includes(name)
          );
          if (newNames.length > 0) {
            set({ uploadedFileNames: [...currentNames, ...newNames] });
          }
        } else {
          uploadFailed();
          get().setError(`File upload failed: HTTP ${uploadRes.status}`);
          return;
        }
      } catch (err: unknown) {
        uploadFailed();
        if (err instanceof Error && err.name === 'AbortError') {
          set({ isStreaming: false, abortController: null });
          return;
        }
        get().setError(err instanceof Error ? err.message : 'File upload failed');
        return;
      }
    }

    // Remember what was sent so retryLastTurn can replay it faithfully —
    // before adoptDraft, whose failure is retried with these names.
    set({ lastSentFileNames: file_name ?? null, retryFiles: [] });

    if (!convId) {
      convId = await adoptDraft(question, controller.signal);
      if (!convId) return;
    }
    const conversationId = convId;

    const payload: Record<string, unknown> = {
      user_question: question,
      history,
      stream: true,
      conversation_id: conversationId,
    };
    if (model) payload.model_name = model;
    const effort = effectiveEffort(get().models, model, get().thinkingEffort);
    if (effort) payload.thinking_effort = effort;
    if (file_name) payload.file_name = file_name;
    if (file_urls) payload.file_urls = file_urls;
    if (skills?.length) payload.skills = skills;
    if (Object.keys(priorFiles).length > 0) payload.prior_files = priorFiles;
    // The user message from the failed attempt is already persisted — tell the
    // backend not to insert it again.
    if (isRetry) payload.retry = true;
    if (replace) {
      payload.replace_question = replace.original;
      if (replace.keepFiles.length) payload.keep_files = replace.keepFiles;
      if (replace.failed) payload.retry = true;
    }

    const counter = { n: 0 };
    // Once the POST is accepted the run exists server-side (detached), so any
    // later stream failure must re-attach — even before the first event.
    let started = false;
    try {
      const response = await fetch('/api/DeepResearchAgent', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          ...apiHeaders(),
        },
        body: JSON.stringify(payload),
        signal: controller.signal,
      });

      if (handleAuthFailure(response)) return;
      if (response.status === 409) {
        get().setError('该对话已有一轮研究正在进行（可能在其他标签页），请等待其完成或先停止');
        return;
      }
      if (response.status === 412) {
        get().setError('这一轮之后对话已有新内容（可能在其他标签页），没能替换原来的问题。请刷新页面后再编辑');
        return;
      }
      if (!response.ok) {
        throw new Error(`HTTP ${response.status}: ${response.statusText}`);
      }
      started = true;

      // Scoped to conversationId: once the user has moved to another conversation the
      // subscription is aborted, but never let a straggler land in the wrong one.
      await readSSE(response, counter, e => {
        if (get().currentConversationId === conversationId) get().handleSSEEvent(e);
      });
      // The body ended cleanly but neither `complete` nor `error` arrived
      // (e.g. a proxy closed the stream gracefully): the run is detached
      // server-side and may still be going — re-attach, exactly as resumeRun
      // does for its own streams, instead of leaving the UI "streaming" forever.
      if (get().isStreaming && get().currentConversationId === conversationId) {
        set({ isStreaming: false, abortController: null });
        await get().resumeRun(conversationId, counter.n);
      }
    } catch (err: unknown) {
      if (err instanceof Error && err.name === 'AbortError') {
        set({ isStreaming: false, abortController: null });
        return;
      }
      set({ isStreaming: false, abortController: null });

      // The run is detached server-side — a dropped stream does not stop it.
      // Re-attach and continue from the last event we processed. That only
      // makes sense if the stream had actually started; if we never got a
      // single event (backend down, bad gateway) surface the failure instead.
      const msgs = get().messages;
      const last = msgs[msgs.length - 1];
      const hadProgress = started || counter.n > 0
        || (!!last && last.role === 'assistant' && last.segments.length > 0);

      if (hadProgress) {
        await get().resumeRun(conversationId, counter.n);
      } else {
        const detail = err instanceof Error ? err.message : String(err);
        get().setError(`请求失败：${detail}（请确认后端服务已启动）`);
      }
    }
  },

  /**
   * Re-attach to a detached server-side run (GET /runs/{id}?after=N) and keep
   * applying its events. `after` = events already applied to the trailing
   * assistant message (0 on page load, where a fresh placeholder is replayed
   * into from the start). Network failures retry with backoff; a 404 means
   * the run is no longer held, so its result (if any) is in the DB → poll.
   */
  resumeRun: async (convId: string, after: number) => {
    const controller = new AbortController();
    set({ abortController: controller, isStreaming: true });
    const counter = { n: after };
    for (let attempt = 0; attempt < 6; attempt++) {
      if (attempt > 0) await sleep(Math.min(2000 * attempt, 8000));
      if (controller.signal.aborted || get().currentConversationId !== convId) return;
      try {
        const res = await fetch(`/api/runs/${convId}?after=${counter.n}`, {
          headers: apiHeaders(),
          signal: controller.signal,
        });
        if (handleAuthFailure(res)) return;
        if (res.status === 404) break;
        if (!res.ok) continue;
        await readSSE(res, counter, e => {
          if (get().currentConversationId === convId) get().handleSSEEvent(e);
        });
        // Stream ended: the run finished. `complete` / `error` already
        // cleared isStreaming; if neither arrived, fall back to the DB.
        if (!get().isStreaming) return;
        break;
      } catch (err: unknown) {
        if (err instanceof Error && err.name === 'AbortError') return;
        // network error — retry
      }
    }
    if (get().currentConversationId !== convId) return;
    set({ isStreaming: false, abortController: null });
    get().startRecovery(convId);
  },

  startRecovery: (convId: string) => {
    const { isRecovering, recoveryTimer } = get();
    if (isRecovering) return;
    if (recoveryTimer) clearInterval(recoveryTimer);

    set({ isRecovering: true });

    let attempts = 0;
    const maxAttempts = 40; // 2 minutes at 3s intervals

    const timer = setInterval(async () => {
      attempts++;
      if (attempts > maxAttempts) {
        get().stopRecovery();
        get().setError('连接中断，请刷新页面查看完整结果');
        return;
      }

      try {
        const res = await fetch(`/api/conversations/${convId}`, { headers: apiHeaders() });
        if (!res.ok) return;

        const data = await res.json();

        // Still running server-side: polling the DB would just time out on a
        // long run. Re-attach instead — replay the whole run into a fresh
        // placeholder (the partial message's event offset is unknown here).
        if (data.running === true) {
          get().stopRecovery();
          if (get().currentConversationId !== convId) return;
          set(state => {
            const msgs = [...state.messages];
            const last = msgs[msgs.length - 1];
            const placeholder: Message = {
              id: last?.role === 'assistant' ? last.id : generateId(),
              role: 'assistant', content: '', segments: [],
              filesUrl: {}, picsUrl: [], isStreaming: true,
            };
            if (last?.role === 'assistant') msgs[msgs.length - 1] = placeholder;
            else msgs.push(placeholder);
            return { messages: msgs };
          });
          get().resumeRun(convId, 0);
          return;
        }

        const dbMsgs: Record<string, unknown>[] = data.messages || [];

        // The answer to THIS turn is an assistant row after the last user
        // row. Taking simply the last assistant row adopted the *previous*
        // turn's answer whenever this turn wrote none (backend restart,
        // cancelled run) — showing an old answer as the reply to a new question.
        let lastUserIdx = -1;
        for (let i = dbMsgs.length - 1; i >= 0; i--) {
          if (dbMsgs[i].role === 'user') { lastUserIdx = i; break; }
        }
        let lastDB: Record<string, unknown> | null = null;
        for (let i = dbMsgs.length - 1; i > lastUserIdx; i--) {
          if (dbMsgs[i].role === 'assistant') {
            lastDB = dbMsgs[i];
            break;
          }
        }
        if (!lastDB) return;

        // A failed turn is persisted flagged with `error` — terminal too: show
        // it (with the retry button) instead of polling until the timeout.
        const dbError = (lastDB.error as string | null | undefined) || undefined;
        const dbSegments = lastDB.segments as string | undefined;
        let segs: Segment[] = [];
        if (dbSegments && dbSegments !== '[]') {
          try {
            segs = JSON.parse(dbSegments) as Segment[];
          } catch {
            if (!dbError) return; // malformed, wait for next poll
          }
        } else if (!dbError) {
          return; // not saved yet, keep polling
        }

        // A complete response must have at least one answer segment
        if (!dbError && !segs.some(s => s.type === 'answer')) return;

        // Success — replace partial message with the complete one from DB
        // Clear timer synchronously; collapse state updates into a single set() to avoid
        // an intermediate render with isRecovering=false but still-partial message.
        const { recoveryTimer: rt } = get();
        if (rt) clearInterval(rt);

        set(state => {
          // Guard: user may have switched conversations while fetch was in flight
          if (state.currentConversationId !== convId) {
            return { recoveryTimer: null, isRecovering: false };
          }

          const msgs = [...state.messages];
          const last = msgs[msgs.length - 1];

          const filesUrl: Record<string, string> =
            typeof lastDB!.files_url === 'string'
              ? JSON.parse(lastDB!.files_url as string)
              : (lastDB!.files_url as Record<string, string> || {});

          const picsUrl: string[] =
            typeof lastDB!.pics_url === 'string'
              ? JSON.parse(lastDB!.pics_url as string)
              : (lastDB!.pics_url as string[] || []);

          const completeMsg: Message = {
            id: last?.id || generateId(),
            role: 'assistant',
            content: (lastDB!.content as string) || '',
            segments: segs,
            filesUrl,
            picsUrl,
            isStreaming: false,
            searchCount: (lastDB!.search_count as number | null) ?? undefined,
            processingTime: (lastDB!.processing_time as number | null) ?? undefined,
            tokenUsage: parseTokenUsage((lastDB! as Record<string, unknown>).token_usage),
            error: dbError,
          };

          if (last && last.role === 'assistant') {
            msgs[msgs.length - 1] = completeMsg;
          } else {
            msgs.push(completeMsg);
          }

          // Merge accumulated files
          let mergedFiles = { ...state.files };
          if (Object.keys(filesUrl).length > 0) {
            mergedFiles = { ...mergedFiles, ...filesUrl };
          }

          return { messages: msgs, files: mergedFiles, isRecovering: false, recoveryTimer: null };
        });

        // Pick up the server-derived title (see the `complete` handler above).
        if (get().currentConversationId) {
          get().fetchConversations();
        }
      } catch {
        // Network error during recovery polling — keep trying
      }
    }, 3000);

    set({ recoveryTimer: timer });
  },

  /** Stop following the current run *locally* (abort the subscription, stop
   *  recovery). The run itself continues server-side — used when the user
   *  leaves the conversation; stopping it is stopStream's explicit cancel. */
  detachStream: () => {
    // Tokens already received belong to this conversation's messages, which
    // a switch is about to replace — apply them now, never into the next one.
    get().flushTokens();
    const { abortController, recoveryTimer, isStreaming } = get();
    if (abortController) abortController.abort();
    if (recoveryTimer) clearInterval(recoveryTimer);
    set({ abortController: null, isStreaming: false, recoveryTimer: null, isRecovering: false });
    // The conversation being left may still be running — refresh the list so
    // the sidebar shows its spinner right away.
    if (isStreaming) get().fetchConversations();
  },

  stopRecovery: () => {
    const { recoveryTimer } = get();
    if (recoveryTimer) {
      clearInterval(recoveryTimer);
      set({ recoveryTimer: null, isRecovering: false });
    }
  },

  stopStream: () => {
    // What arrived before the stop is part of the answer being closed.
    get().flushTokens();
    const { abortController, currentConversationId, isStreaming } = get();
    if (abortController) {
      abortController.abort();
    }
    // Closing the stream no longer stops the run (it is detached server-side
    // so a refresh can't kill it) — stopping has to be explicit.
    if (isStreaming && currentConversationId) {
      fetch(`/api/runs/${currentConversationId}/cancel`, {
        method: 'POST', headers: apiHeaders(),
      }).catch(() => { /* best-effort */ });
    }
    // Messages sent to the run that it never read go back to the composer.
    get().restoreUnappliedSteers();
    // Aborting the fetch only stops the store-level flag. The *message* also
    // carries isStreaming, and MessageBubble gates the tool-call spinner, the
    // file cards and the copy/share bar on it — leaving it true stripped the
    // message of its controls and left a timer spinning forever.
    set(state => {
      const msgs = [...state.messages];
      const last = msgs[msgs.length - 1];
      if (last && last.role === 'assistant' && last.isStreaming) {
        if (last.segments.length === 0) {
          msgs.pop(); // nothing was generated — drop the empty placeholder
        } else {
          msgs[msgs.length - 1] = { ...last, isStreaming: false };
        }
      }
      return {
        messages: msgs, isStreaming: false, abortController: null,
        // Cancellation unwinds the run → the desktop sandbox is killed → the
        // stream URL (a live credential) is dead. The server-side takeover
        // hold dies with the run's cleanup too.
        ...TURN_CLEARED,
      };
    });
    get().stopRecovery();
  },

  replaceLastTurn: (content, model, edit) => {
    const msgs = get().messages;
    let userIdx = -1;
    for (let i = msgs.length - 1; i >= 0; i--) {
      if (msgs[i].role === 'user') { userIdx = i; break; }
    }
    if (userIdx === -1 || msgs[userIdx].id !== edit.messageId || get().isStreaming) return false;
    const failed = !msgs.slice(userIdx + 1).some(m => m.role === 'assistant' && !m.error);
    const history = buildHistory(msgs.slice(0, userIdx));
    set({ messages: msgs.slice(0, userIdx) });
    get().addUserMessage(content, edit.keepFiles);
    void get().startStream(content, history, model, {
      replace: { original: edit.original, keepFiles: Object.keys(edit.keepFiles), failed },
    });
    return true;
  },

  retryLastTurn: async () => {
    const state = get();
    if (state.isStreaming) return;

    const msgs = state.messages;
    let userIdx = -1;
    for (let i = msgs.length - 1; i >= 0; i--) {
      if (msgs[i].role === 'user') { userIdx = i; break; }
    }
    if (userIdx === -1) return;
    const question = msgs[userIdx].content;

    // Same history construction as ChatPage.handleSend, up to the retried turn.
    const history = buildHistory(msgs.slice(0, userIdx));

    // Drop the failed assistant message(s); keep the user message.
    set({ messages: msgs.slice(0, userIdx + 1) });
    await get().startStream(question, history, state.selectedModel, { retry: true });
  },
});
