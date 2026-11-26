export interface SSEThinkingEvent {
  type: 'thinking';
  id: string;
  content: string;
  datetime: string;
}

export interface SSETextEvent {
  type: 'text';
  id: string;
  content: string;
  datetime: string;
}

export interface SSEToolCallDeltaEvent {
  type: 'tool_call_delta';
  id: string;
  index: number;
  content: string;
  datetime: string;
}

/** execute_bash's `description` (the model's label for the step), sent once
    complete — before the command's deltas or after them, as the model wrote
    the arguments. Display text only: the command alone says what the step is. */
export interface SSEToolCallDescEvent {
  type: 'tool_call_desc';
  id: string;
  index: number;
  description: string;
  datetime: string;
}

export interface SSEToolCallEvent {
  type: 'tool_call';
  id: string;
  index: number;
  command: string;
  /** execute_bash only, when the model gave one (cleaned server-side). */
  description?: string;
  datetime: string;
  /** Set on every call of a parallel group (calls of one round that ran at
      the same time): the group's first index and its size. */
  parallel_group?: number;
  parallel_size?: number;
}

export interface SSEToolRespEvent {
  type: 'tool_resp';
  id: string;
  index: number;
  response: string;
  exit_code: number;
  exec_time?: number;
  /** Set when this call was an edit_file that saved a memory write. */
  memory?: MemoryWrite;
  /** /api/look-image URLs of what this call's dra-look showed the model. */
  images?: string[];
  /** Set when this call was a `dra-schedule propose` (the 定时任务草稿 card). */
  schedule_proposal?: ScheduleProposal;
  datetime: string;
}

/** A scheduled task the agent proposed (dra-schedule) — created only when
    the user confirms it in the task editor. No `timezone`: the browser's. */
export interface ScheduleProposal {
  id: string;
  name: string;
  prompt: string;
  schedule: ScheduleSpec;
  conversation_mode: ConversationMode;
  timezone?: string;
}

/** A saved memory write, as carried by its tool_resp (撤销 in the transcript). */
export interface MemoryWrite {
  file_id: string;
  revision_id: number;
  scope: 'user' | 'project';
  name: string;
  path: string;
  created: boolean;
}

/**
 * Per-turn token accounting — summed over every model round of the turn by
 * the backend (each round re-sends the full history), plus whatever the
 * in-sandbox sub-agents reported back. `cached_tokens` is the prompt-cache
 * hit count; `image_tokens` is the vision cost, 0 when the provider does not
 * break it out.
 */
export interface TokenUsage {
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  cached_tokens: number;
  image_tokens: number;
}

export interface SSECompleteEvent {
  type: 'complete';
  id: string;
  think: string;
  answer: string;
  segments: Segment[];
  /** Only on connection-bound (no conversation_id) streams — detached runs omit it. */
  history?: unknown[];
  pics_url: string[];
  files_url: Record<string, string>;
  search_count: number;
  processing_time: number;
  token_usage?: TokenUsage;
  /** false = the turn failed: `answer` is only the last intermediate narration. */
  ok?: boolean;
  error?: string | null;
  /** The turn's workspace snapshot still runs (after the answer): files
      outside outputs/ become previewable when the `workspace` live event says so. */
  workspace_saving?: boolean;
  datetime: string;
}

export interface SSEErrorEvent {
  type: 'error';
  message: string;
}

export interface SSEPlanUpdateEvent {
  type: 'plan_update';
  id: string;
  content: string;
  datetime: string;
}

export interface SSEWorkspaceUpdateEvent {
  type: 'workspace_update';
  id: string;
  /** Live sandbox tree: path → [mtime, size]. Same shape as the snapshot manifest. */
  files: Record<string, [number, number]>;
  /** Set when `files` holds only the newest entries (the listing cap). */
  files_truncated?: boolean;
  /** How many files the full scan found, and their bytes (set with files_truncated). */
  files_total?: number;
  files_size?: number;
  datetime: string;
}

/** One compression of the agent's context: earlier tool rounds were folded
    into a note it continues from. Token counts are estimates. */
export interface CompactionInfo {
  mode: 'summary' | 'trim';
  /** tool rounds folded away */
  rounds: number;
  before: number;
  after: number;
  /** newest rounds that stayed verbatim */
  tail_rounds?: number;
  /** DB row holding the note — the text is fetched on demand when the live
      event's inline `note` is gone (i.e. after a refresh/replay) */
  compaction_id?: number | null;
  /** the note text. Rides the LIVE event only; the persisted segment drops
      it to keep conversation loads lean */
  note?: string;
  note_chars?: number;
  /** why the summary call failed — present only for mode 'trim', where no
      note exists and older tool outputs were trimmed instead */
  error?: string | null;
  model?: string;
}

/** The agent's context was compressed mid-turn (its sandbox and files were
    not touched). */
export interface SSEContextCompactedEvent extends CompactionInfo {
  type: 'context_compacted';
  id: string;
  datetime: string;
}

export interface SSEDesktopStreamEvent {
  type: 'desktop_stream';
  id: string;
  /** View-only noVNC URL. It CARRIES THE STREAM PASSWORD (a live credential) —
      rendered only as an iframe src in DesktopPanel, never persisted. */
  url: string;
  datetime: string;
}

/** Human takeover of the desktop started / ended (server truth — includes
    the server's auto-release of a forgotten takeover). */
export interface SSEDesktopTakeoverEvent {
  type: 'desktop_takeover';
  id: string;
  active: boolean;
  datetime: string;
}

/** The agent is waiting for the user: a desktop hand-off
    (`dra-desktop ask-human`) or a general `dra-ask` question. Ends with
    `active: false` (answered / skipped / timed out / turn over). */
export interface SSEHumanRequestEvent {
  type: 'human_request';
  /** SSE envelope (per-stream id) — NOT the request id. */
  id: string;
  active: boolean;
  /** broker request id (uuid hex); use it for the answer endpoint. */
  request_id?: string;
  kind?: 'question' | 'desktop';
  prompt?: string;
  options?: string[];
  /** seconds the agent waits before giving up */
  timeout?: number;
  /** fallback the agent will use on timeout, if it gave one */
  default?: string;
  /** server epoch seconds */
  started_at?: number;
  /** 'javis': a task's question Javis may answer first; sent again as 'owner'
      when it did not. */
  to?: 'owner' | 'javis';
  datetime: string;
}

/** Client-side view of the pending human request. */
export interface HumanRequest {
  requestId: string;
  kind: 'question' | 'desktop';
  prompt: string;
  options: string[];
  timeout: number;
  defaultAnswer: string;
  /** client epoch ms (mapped from the server's started_at) */
  startedAt: number;
  /** Not the user's to answer (yet): Javis is being asked. */
  toJavis?: boolean;
}

/** A message the user sent mid-run reached the agent (it is in its context now). */
export interface SSEUserSteerEvent {
  type: 'user_steer';
  id: string;
  steer_id: string;
  text: string;
  /** Javis sent it to its task (from a turn the owner typed / an event turn);
      absent: the user typed it. */
  sender?: 'typed' | 'event';
  datetime: string;
}

export type BgAgentStatus = 'running' | 'done' | 'failed' | 'cancelled';

/** How full the main agent's context is (the composer's ring). Not spend: it
    can fall, when a compaction folds the transcript. */
export interface SSEContextUsageEvent {
  type: 'context_usage';
  tokens: number;
  window: number;
  /** Where compaction fires, well short of the window. */
  threshold: number;
  compactions: number;
}

/** A background sub-agent of this turn started / finished (status chip). */
export interface SSEBgAgentEvent {
  type: 'bg_agent';
  id: string;
  name: string;
  status: BgAgentStatus;
  started_at: number;
  finished_at: number | null;
  tool_calls: number;
  runs: number;
  /** The tool call whose trace its steps go to (started or `send`-continued it). */
  tool_index?: number | null;
  datetime: string;
}

/** What the agent was told when a background sub-agent finished (feed row). */
export interface BgAgentNotice {
  name: string;
  status: BgAgentStatus;
  tool_calls: number;
  elapsed: number;
  work_dir: string;
  runs: number;
  tool_index?: number | null;
}

/**
 * One step of a sub-agent's live trajectory (backend subagent_trace.py). Every
 * event names its agent and a per-agent `seq`; the rest depends on `kind`.
 */
export interface SubagentTraceEvent {
  agent: string;
  seq: number;
  ts: number;
  kind: 'start' | 'text' | 'tool' | 'result' | 'end';
  // start
  name?: string;
  task?: string;
  parent?: string | null;
  parent_call?: string | null;
  resumed?: boolean;
  // text
  round?: number;
  text?: string;
  // tool / result
  call?: string;
  tool?: string;
  command?: string;
  description?: string;
  exit_code?: number;
  stdout?: string;
  stderr?: string;
  duration?: number;
  // end
  status?: SubagentStatus;
  tool_calls?: number;
  elapsed?: number;
  result?: string;
}

export type SubagentStatus = 'running' | 'done' | 'error' | 'timeout' | 'limit' | 'stopped' | 'cancelled';

/** New steps of the sub-agents started by tool call `tool_index`. */
export interface SSESubagentTraceEvent {
  type: 'subagent_trace';
  id: string;
  trace_id: string;
  tool_index: number;
  events: SubagentTraceEvent[];
  datetime: string;
}

/** A top-level sub-agent of a tool call, as stored on its tool_call segment. */
export interface SubagentSummary {
  id: string;
  name: string;
  status: SubagentStatus;
  tool_calls: number;
  elapsed: number;
}

export interface SSEBgAgentNoticeEvent extends BgAgentNotice {
  type: 'bg_agent_notice';
  id: string;
  datetime: string;
}

/** The turn failed with mid-run messages still queued — they never reached the agent. */
export interface SSESteerUnappliedEvent {
  type: 'steer_unapplied';
  id: string;
  items: { steer_id: string; text: string }[];
  datetime: string;
}

/** A model round starts: what a retry of it would take back starts here. */
export interface SSERoundBeginEvent {
  type: 'round_begin';
  id: string;
  datetime: string;
}

/** This turn waits for the previous turn's workspace save before it starts. */
export interface SSEWorkspaceWaitEvent {
  type: 'workspace_wait';
  /** The wait is over (the turn's own setup follows). */
  done?: boolean;
}

export type ModelRetryReason = 'connection' | 'timeout' | 'rate_limit' | 'server_error' | 'stream_cut';

/** The model call failed transiently: the round's output so far is void, and it goes again after `delay` seconds. */
export interface SSEModelRetryEvent {
  type: 'model_retry';
  id: string;
  attempt: number;
  delay: number;
  reason: ModelRetryReason;
  datetime: string;
}

export interface BgAgentView {
  name: string;
  status: BgAgentStatus;
  startedAt: number;
  finishedAt: number | null;
  toolCalls: number;
  runs: number;
  /** The tool call whose trace shows its steps (null: not traced). */
  toolIndex?: number | null;
}

export type SSEEvent = SSEContextUsageEvent | SSEThinkingEvent | SSETextEvent | SSEToolCallDeltaEvent | SSEToolCallDescEvent | SSEToolCallEvent | SSEToolRespEvent | SSECompleteEvent | SSEErrorEvent | SSEPlanUpdateEvent | SSEWorkspaceUpdateEvent | SSEContextCompactedEvent | SSEDesktopStreamEvent | SSEDesktopTakeoverEvent | SSEHumanRequestEvent | SSEUserSteerEvent | SSEBgAgentEvent | SSEBgAgentNoticeEvent | SSESteerUnappliedEvent | SSERoundBeginEvent | SSEModelRetryEvent | SSEWorkspaceWaitEvent | SSESubagentTraceEvent;

/**
 * Workspace manifest — from the `workspace_update` SSE feed while a turn runs,
 * or parsed from `conversations.snapshot_manifest` on load. File values are
 * [mtime, size]; null when synthesized from legacy data without metadata.
 */
export interface WorkspaceManifest {
  files: Record<string, [number, number] | null>;
  git_repos?: string[];
  total_files?: number;
  total_size?: number;
  /** `files` lists only the most recently modified entries (the backend's
   *  `workspace_list_max_files`); `files_total` / `files_size` count every
   *  listable file — the same measure the panel sums over an uncut listing
   *  (`total_files` / `total_size` also count `.git` internals). */
  files_truncated?: boolean;
  files_total?: number;
  files_size?: number;
}

export interface Segment {
  // 'plan' segments carry the agent's TODO.md; they are persisted with the
  // message but rendered as a PlanCard, never inline in the segment flow.
  // 'compaction' marks where the agent's context was compressed (content is
  // the JSON stats from the backend); rendered as a divider in the feed.
  // 'steer' is a message the user sent mid-run (content = its text);
  // 'notice' a finished background sub-agent (content = BgAgentNotice JSON).
  type: 'think' | 'answer' | 'tool_call' | 'tool_resp' | 'plan' | 'compaction' | 'steer' | 'notice';
  content: string;
  startTime: number;
  toolIndex?: number;
  command?: string;
  /** tool_call of execute_bash: the model's own label for the step (see
      toolLabel — shown for plain bash / Python steps only). */
  description?: string;
  responseText?: string;
  exitCode?: number;
  execTime?: number;
  memory?: MemoryWrite;
  images?: string[];
  /** tool_resp of a `dra-schedule propose`: the 定时任务草稿 card under the answer. */
  scheduleProposal?: ScheduleProposal;
  /** steer segment: the id the server gave the message. */
  steerId?: string;
  /** steer segment: Javis sent it (see SSEUserSteerEvent.sender). */
  sender?: 'typed' | 'event';
  /** tool_call of a parallel group: the group's first toolIndex and size. */
  parallelGroup?: number;
  parallelSize?: number;
  /** tool_call that started sub-agents: their stored trajectory (fetched on
      demand) and a summary of the top-level ones for the feed row. */
  traceId?: string;
  subagents?: SubagentSummary[];
}

export interface User {
  id: string;
  username: string;
  created_at: string;
  is_admin?: boolean;
}

export interface Conversation {
  id: string;
  title: string;
  created_at: string;
  updated_at: string;
  pinned: boolean;
  /** A detached run is still in flight server-side (sidebar spinner). */
  running?: boolean;
  /** Set when a scheduled task produced this conversation (sidebar clock
      icon + the chat banner). Cleared server-side when the task is deleted. */
  scheduled_task_id?: string | null;
  /** Set on a Javis task's conversation (dra-task): it is reached from the
      main line's 任务 strip, not listed in the sidebar (search finds it). */
  javis_task_id?: string | null;
  /** The newest answer finished while the user was not looking at it:
      'done' / 'failed' (sidebar dot), null once seen. Server-side state. */
  unread?: 'done' | 'failed' | null;
  /** The project it belongs to (its instructions + files ride every turn).
      Null when unfiled; set back to null when the project is deleted. */
  project_id?: string | null;
  /** Put away by the user: hidden from the sidebar list (still searchable,
      still opens). Server-side; new activity clears it. */
  archived?: boolean;
  archived_at?: string | null;
}

/** A sidebar batch action (multi-select, drag & drop). */
export type ConversationBatchAction = 'archive' | 'unarchive' | 'move' | 'delete';

export interface ConversationBatchResult {
  done: string[];
  failed: { id: string; error: string }[];
}

/** A project: a group of conversations sharing instructions + files. */
export interface Project {
  id: string;
  name: string;
  instructions: string;
  created_at: string;
  updated_at: string;
  file_count: number;
  files_size: number;
  conversation_count: number;
  /** Present on GET /projects/{id} (and after edits). */
  files?: ProjectFile[];
}

export interface ProjectFile {
  id: string;
  name: string;
  size: number;
  created_at: string;
  /** Set when the file was added from a conversation's result file. */
  source?: ProjectFileSource | null;
}

export interface ProjectFileSource {
  conversation_id: string;
  path: string;
  title: string;
  /** The conversation has since produced a newer version of that output. */
  has_newer: boolean;
  latest_url: string | null;
}

/** GET /projects/{id}/outputs — newest version of one result file. */
export interface ProjectOutput {
  conversation_id: string;
  title: string;
  path: string;
  name: string;
  url: string;
  created_at: string;
  /** 0-based turn that produced this version (jump target). */
  turn: number;
  versions: number;
  size: number | null;
  /** The project file copied from this output, and whether it is this version. */
  project_file: { id: string; name: string; current: boolean } | null;
}

export interface ProjectLimits {
  max_files: number;
  file_max_bytes: number;
  total_max_bytes: number;
  instructions_max_chars: number;
  name_max_chars: number;
}

/** GET /conversations/search — one conversation with its matching rows. */
export interface SearchResult {
  conversation_id: string;
  title: string;
  pinned: boolean;
  updated_at: string;
  project_id?: string | null;
  archived?: boolean;
  title_hit: boolean;
  /** javis.md §P3.31: the main line, a Javis task (with its status), or an
      independent chat. Missing from an older backend. */
  kind?: 'mainline' | 'task' | 'chat';
  task_status?: 'queued' | 'running' | 'done' | 'failed' | 'cancelled' | null;
  /** Plain-text snippets (the client highlights); `turn` is 0-based. An
      event turn's hit (`source: 'event'`) carries its head, for a label, and
      whether the match is in it (then the snippet adds nothing). */
  hits: {
    role: 'user' | 'assistant'; snippet: string; turn: number;
    source?: 'event'; head?: string; match_in_head?: boolean;
  }[];
}

/** A public share page — owned, listable, revocable. */
export interface Share {
  token: string;
  conversation_id: string | null;
  scope: 'all' | 'turn' | 'legacy';
  turn: number | null;
  title: string;
  url: string;
  created_at: string;
  updated_at: string;
  include_process: boolean;
  /** Published as an HTML file before pages moved into the app; updating moves it. */
  legacy: boolean;
}

/** GET /public/shares/:token — a frozen, whitelisted copy of the conversation. */
export interface SharedMessage {
  role: 'user' | 'assistant';
  content: string;
  source?: 'scheduled' | null;
  failed?: boolean;
  files?: Record<string, string>;
  sources?: { url: string; title?: string | null; snippet?: string | null }[];
  searchCount?: number | null;
  processingTime?: number | null;
  /** Only when the owner chose to include the research process. */
  segments?: Segment[];
}

export interface SharedPage {
  title: string;
  scope: 'all' | 'turn';
  turn: number | null;
  include_process: boolean;
  updated_at: string;
  messages: SharedMessage[];
}

export interface Message {
  id: string;
  role: 'user' | 'assistant' | 'system';
  content: string;
  segments: Segment[];
  filesUrl: Record<string, string>;
  picsUrl: string[];
  isStreaming: boolean;
  error?: string;
  searchCount?: number;
  processingTime?: number;
  tokenUsage?: TokenUsage;
  /** Who sent this user message: 'scheduled' = a scheduled task; 'event' =
      Javis's own events (a follow-up it set, a task delivered into the main line). */
  source?: MessageSource;
  /** Skills the user picked for this turn (user messages only). */
  skills?: string[];
  /** Epoch ms: a question when it was sent, an answer when its turn finished
      (messages.created_at). Missing on a turn still running. */
  createdAt?: number;
}

/** A messages.skills value (TEXT JSON list, nullable) → names, or undefined. */
export function parseSkillNames(raw: unknown): string[] | undefined {
  let v: unknown = raw;
  if (typeof raw === 'string') {
    try { v = JSON.parse(raw); } catch { return undefined; }
  }
  if (!Array.isArray(v)) return undefined;
  const names = v.filter((n): n is string => typeof n === 'string' && n.length > 0);
  return names.length ? names : undefined;
}

/** Compact token count: 987 → "987", 12345 → "12.3K", 2_400_000 → "2.4M". */
export function formatTokens(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}K`;
  return `${Math.round(n)}`;
}

/** Normalize a DB/SSE token_usage payload; undefined when absent or malformed. */
export function parseTokenUsage(raw: unknown): TokenUsage | undefined {
  let obj: unknown = raw;
  if (typeof raw === 'string' && raw) {
    try { obj = JSON.parse(raw); } catch { return undefined; }
  }
  if (!obj || typeof obj !== 'object' || Array.isArray(obj)) return undefined;
  const o = obj as Record<string, unknown>;
  const total = o.total_tokens;
  if (typeof total !== 'number' || !Number.isFinite(total)) return undefined;
  const num = (v: unknown): number => (typeof v === 'number' && Number.isFinite(v) ? v : 0);
  return {
    prompt_tokens: num(o.prompt_tokens),
    completion_tokens: num(o.completion_tokens),
    total_tokens: total,
    cached_tokens: num(o.cached_tokens),
    image_tokens: num(o.image_tokens),
  };
}

/** One model this deployment offers — GET /api/model-info (the backend's
    config.PROFILE; endpoints and keys never leave the server). */
export interface ModelInfo {
  name: string;
  /** `reasoning_effort` levels the model accepts; empty = no depth control,
      and the thinking badge is not shown. */
  reasoning_efforts: string[];
  default_reasoning_effort: string | null;
  /** The backend has its endpoint and key (absent from an older backend:
      read as configured). */
  configured?: boolean;
}

export interface ModelInfoResponse {
  default_model: string;
  models: ModelInfo[];
  /** Where the code sandbox runs: an e2b cloud sandbox, or a docker container
      on this machine whose workspace is a host directory (no snapshots). */
  sandbox_backend?: SandboxBackend;
  /** Docker backend only: the host directory holding `<conversation id>/`. */
  workspace_root?: string | null;
  /** Docker backend only: the host can show that directory in its file
      manager (POST /api/workspace-open/:id); null on a headless host. */
  workspace_opener?: WorkspaceOpener | null;
}

export type SandboxBackend = 'e2b' | 'docker';
export type WorkspaceOpener = 'finder' | 'files';

/** Composer labels for the reasoning levels a backend may offer. A level not
    listed here is shown as-is (a new model must not break the badge). */
export const THINKING_EFFORT_LABELS: Record<string, string> = {
  low: '低',
  medium: '中',
  high: '高',
  xhigh: '超高',
};

export const TOOL_CALL_RE = /<!--DRA:TOOL_CALL:START:(\d+)-->\s*\n```(?:dra_tool_call)?\n([\s\S]*?)\n```\s*\n<!--DRA:TOOL_CALL:END:\1-->/g;
export const TOOL_RESP_RE = /<!--DRA:TOOL_RESP:START:(\d+)-->\s*\n```(?:dra_tool_resp)?\n([\s\S]*?)\n```\s*\n<!--DRA:TOOL_RESP:END:\1-->/g;

export const THINK_RE = /<!--DRA:THINK-->([\s\S]*?)<!--DRA:THINK:END-->/g;

/**
 * Extract only the final answer from an assistant message for history compression.
 *
 * Each agent turn may involve N LLM calls. The first N-1 calls produce intermediate
 * narration ("I'll search for X...") followed by tool calls, and only the N-th call
 * produces the actual answer. This function discards all intermediate narration and
 * retains only the text after the last DRA marker (think / tool_call / tool_resp).
 */
export function stripMarkers(text: string): string {
  const draEnd = /<!--DRA:(?:THINK:END|TOOL_CALL:END:\d+|TOOL_RESP:END:\d+)-->/g;
  let lastEnd = 0;
  let m: RegExpExecArray | null;
  while ((m = draEnd.exec(text)) !== null) {
    lastEnd = m.index + m[0].length;
  }
  if (lastEnd > 0) {
    return text.slice(lastEnd).replace(/\n{2,}/g, '\n\n').trim();
  }
  // No markers — direct answer (e.g. non-streaming path)
  return text.replace(/\n{2,}/g, '\n\n').trim();
}

/**
 * Lower-cased file extension including the dot, or '' when there is none.
 *
 * `name.slice(name.lastIndexOf('.'))` returns the *last character* for a
 * dotless name ("Makefile" → "e"), so guard the -1.
 */
export function extOf(name: string): string {
  const base = name.slice(name.lastIndexOf('/') + 1);
  const dot = base.lastIndexOf('.');
  return dot <= 0 ? '' : base.slice(dot).toLowerCase();
}

/**
 * Copy text to clipboard. Uses modern async API when available (secure context),
 * falls back to execCommand for HTTP origins.
 */
export async function copyToClipboard(text: string): Promise<void> {
  if (navigator.clipboard?.writeText) {
    await navigator.clipboard.writeText(text);
    return;
  }
  // Fallback for non-secure context (HTTP)
  const ta = document.createElement('textarea');
  ta.value = text;
  ta.style.position = 'fixed';
  ta.style.left = '-9999px';
  document.body.appendChild(ta);
  ta.select();
  document.execCommand('copy');
  document.body.removeChild(ta);
}

// ── Scheduled tasks (定时任务) ─────────────────────────────────────────────

/** Wall-clock times are interpreted in the task's own `timezone`. */
export type ScheduleSpec =
  | { type: 'once'; run_at: string }                      // "YYYY-MM-DDTHH:MM"
  | { type: 'daily'; time: string }                        // "HH:MM"
  | { type: 'weekly'; days: number[]; time: string }       // 0 = Monday … 6 = Sunday
  | { type: 'monthly'; day: number; time: string }         // short months clamp to their last day
  | { type: 'interval'; hours: number; anchor?: string };  // anchor: server-set UTC grid origin

export type ScheduleType = ScheduleSpec['type'];

export type ConversationMode = 'new' | 'continue' | 'javis';

export type MessageSource = 'scheduled' | 'event' | 'javis_task';

export type TaskRunStatus = 'running' | 'succeeded' | 'failed' | 'cancelled' | 'skipped' | 'missed';

export type TaskRunTrigger = 'schedule' | 'catchup' | 'manual';

export interface TaskRun {
  id: number;
  task_id: string;
  conversation_id: string | null;
  trigger: TaskRunTrigger;
  status: TaskRunStatus;
  scheduled_for: string | null;
  started_at: string;
  finished_at: string | null;
  error: string | null;
  answer_preview: string | null;
  /** TEXT JSON — parse with parseTokenUsage */
  token_usage: string | null;
  processing_time: number | null;
  read: boolean;
  /** inbox rows only */
  task_name?: string;
}

export interface ScheduledTask {
  id: string;
  name: string;
  prompt: string;
  schedule: ScheduleSpec;
  timezone: string;
  conversation_mode: ConversationMode;
  /** continue mode: the task's own conversation (null until the first run) */
  conversation_id: string | null;
  /** Conversations it creates are filed in this project. */
  project_id: string | null;
  /** Skills every run picks (names) — like choosing them with / in the composer. */
  skills?: string[];
  /** Connector ids a run may use; none by default — the others' credentials stay out of its sandbox. */
  connectors?: string[];
  /** Saved from the agent's 定时任务草稿 card: the conversation (null once deleted) and the card. */
  origin_conversation_id?: string | null;
  origin_proposal_id?: string | null;
  enabled: boolean;
  /** UTC ISO; null when paused or a finished one-off */
  next_run_at: string | null;
  last_run_at: string | null;
  last_status: TaskRunStatus | null;
  consecutive_failures: number;
  /** why the server paused it (failure streak / invalid schedule) */
  disabled_reason: string | null;
  created_at: string;
  updated_at: string;
  running: boolean;
  active_run: { run_id: number | null; trigger: TaskRunTrigger; conversation_id: string | null } | null;
  last_run: TaskRun | null;
  /** 'agent': a follow-up Javis set for itself (dra-later); null: the user's own. */
  created_by?: string | null;
}

export interface TaskLimits {
  max_tasks: number;
  min_interval_hours: number;
  max_interval_hours: number;
  name_max_chars: number;
  prompt_max_chars: number;
  max_consecutive_failures: number;
}

/** Body of POST /scheduled-tasks and (partially) PATCH. */
export interface TaskDraft {
  name: string;
  prompt: string;
  schedule: ScheduleSpec;
  timezone: string;
  conversation_mode: ConversationMode;
  enabled: boolean;
  /** File the conversations it creates under this project (null = none). */
  project_id?: string | null;
  skills?: string[];
  connectors?: string[];
  /** Create only: saved from a 定时任务草稿 card (dra-schedule). */
  origin_conversation_id?: string;
  origin_proposal_id?: string;
}
