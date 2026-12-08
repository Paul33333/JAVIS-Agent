"""
Agent execution loop and message utilities.

The system prompt lives in prompts.py, the sandbox → host marker protocol and
tool-result shaping in markers.py.
Priority 3: Unified streaming and non-streaming agent loops via shared
prepare / execute_tool / finalize methods.
"""

import asyncio
import base64
import datetime
import json
import os
import re
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import httpx
from openai import AsyncOpenAI

from agent import subagent_bridge, subagent_trace, turn_records as turn_records_mod
from agent.background_agents import BackgroundAgents
from agent.human_requests import HumanRequestBroker, ask_result_text
from agent.markers import (
    JAVIS_TOOLS,
    _ask_rejection_text,
    _command_invokes_tool,
    _format_cu_output,
    _render_tool_result,
    ask_command_is_standalone,
    command_is_standalone,
    extract_agents_markers,
    extract_ask_markers,
    extract_bg_agent_markers,
    extract_cu_markers,
    extract_desktop_markers,
    extract_javis_markers,
    extract_look_markers,
    extract_schedule_markers,
    extract_usage_markers,
    fold_usage,
    tool_description,
    unknown_call_display,
    unknown_tool_message,
)
from agent.prompts import (
    HANDOVER_MISSING_NOTE,
    MCP_MISSING_NOTE,
    PROJECT_FILES_MISSING_NOTE,
    SKILLS_MISSING_NOTE,
    WORKSPACE_LOST_NOTE,
    WORKSPACE_RESTORED_NOTE,
    summarize_workspace,
)
from agent.steering import SteerQueue, steer_message_text
from agent.subagent_host import dispatch_bash
from agent.vision import (
    VISION_SKIP_NOTE,
    VisionWindow,
    encode_image_data_url,
    eviction_note,
    image_part,
    redact_data_urls,
    sniff_image_mime,
)
from core import db, run_registry, user_events
from core.config import (
    MODEL_SPECS,
    THINKING_MODELS,
    TOOLS_DEFINITION,
    config,
    default_reasoning_effort,
    listing_size,
    logger,
    newest_files,
    redact_secrets,
    register_runtime_secret,
    safe_filename,
    strip_upload_prefix,
    thinking_kwargs,
)
from core.db import add_skill_usage as db_add_skill_usage
from desktop.computer_use import run_computer_use_host
from desktop.desktop_manager import DesktopContext, handoff_result_text, takeover_note
from features import (
    mcp_connectors as mcp_mod,
    mcp_relay,
    memory as memory_mod,
    scheduler as sched_mod,
    skills as skills_mod,
)
from javis import javis_handover, javis_workspace
from sandbox import docker_sandbox, e2b_persist, preview_store
from sandbox.sandbox_manager import (
    SharedSandboxContext,
    _cloud_enabled,
    _get_command_timeout,
    attach_image,
    edit_file_async,
    look_image_key,
    look_image_url,
    new_look_image_name,
    new_upload_key,
    private_object_url,
    put_private_object,
    save_compacted_record,
    spill_tool_output,
)
from shared.context_compaction import (
    ContextMeter,
    clip_output,
    compact_messages,
    context_window,
)
from shared.file_editor import display_command as edit_display_command
from shared.model_retry import RetryBudget, StreamCutOff, plan_retry


def _look_label(path: str) -> str:
    """How an image is named in eviction stubs/notes: the workspace-relative
    path `dra-look` accepts. Scrubbed — it lands in the model context, and a
    file name can embed a credential just like file content can."""
    rel = path[len("/home/user/"):] if path.startswith("/home/user/") else path
    return redact_secrets(rel)


def _write_local_file_to_sandbox(sbx, sandbox_path: str, local_path: str) -> None:
    """Stream a local file into the sandbox. Blocking (e2b network I/O) — call
    via asyncio.to_thread so it doesn't stall the event loop."""
    with open(local_path, "rb") as fh:
        sbx.files.write(sandbox_path, fh)


def _extract_command_from_partial(partial_json: str) -> str:
    """
    Extract the 'command' value from a potentially partial JSON string like
    {"command": "..."}. Handles the case where the closing "} may be missing
    during streaming. Returns empty string if the pattern hasn't appeared yet.
    """
    if not partial_json:
        return ""

    # Try full JSON parse first (complete arguments)
    try:
        data = json.loads(partial_json)
        return data.get("command", "")
    except (json.JSONDecodeError, UnicodeDecodeError):
        pass
    return _extract_partial_string(partial_json, "command") or ""


def _extract_complete_string(partial_json: str, key: str) -> Optional[str]:
    """`key`'s string value in a streaming JSON object, once its closing quote
    has arrived; None before that (or when the key has not appeared). A quote
    inside another string value is escaped (\\"), so it never matches."""
    m = re.search(r'"' + re.escape(key) + r'"\s*:\s*"', partial_json)
    if not m:
        return None
    try:
        value, _end = json.decoder.scanstring(partial_json, m.end(), False)
    except (json.JSONDecodeError, ValueError):
        return None
    return value


# edit_file's string fields, in schema order (the order display_command reads).
_EDIT_STRING_FIELDS = ("action", "path", "file_text", "old_str", "new_str")


def _partial_edit_args(partial_json: str) -> Dict[str, Any]:
    """edit_file arguments as far as they have streamed in: complete JSON when
    it parses, otherwise each string field's text so far (a field that has not
    started is absent) plus any integer / boolean already closed."""
    try:
        data = json.loads(partial_json)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, UnicodeDecodeError):
        pass
    args: Dict[str, Any] = {}
    for key in _EDIT_STRING_FIELDS:
        v = _extract_partial_string(partial_json, key)
        if v is not None:
            args[key] = v
    m = re.search(r'"insert_line"\s*:\s*(-?\d+)\s*[,}]', partial_json)
    if m:
        args["insert_line"] = int(m.group(1))
    if re.search(r'"replace_all"\s*:\s*true', partial_json):
        args["replace_all"] = True
    return args


def _extract_partial_string(partial_json: str, key: str) -> Optional[str]:
    """The (possibly unterminated) JSON string value of `key`, or None when
    the key has not appeared yet."""
    m = re.search(r'"' + re.escape(key) + r'"\s*:\s*"', partial_json)
    if not m:
        return None

    # Walk through the JSON string value, handling escape sequences.
    # Stop at the closing " (if present) or end of input (partial).
    pos = m.end()
    result = []
    i = pos
    while i < len(partial_json):
        ch = partial_json[i]
        if ch == '\\' and i + 1 == len(partial_json):
            # An escape split across chunks: wait for its second half. Emitting
            # the lone backslash now would be wrong once `\"` / `\n` completes,
            # and the client only ever appends deltas.
            break
        if ch == '\\':
            next_ch = partial_json[i + 1]
            escapes = {'"': '"', '\\': '\\', '/': '/', 'n': '\n',
                       't': '\t', 'r': '\r', 'b': '\b', 'f': '\f'}
            if next_ch in escapes:
                result.append(escapes[next_ch])
                i += 2
            elif next_ch == 'u':
                if i + 5 < len(partial_json):
                    try:
                        result.append(chr(int(partial_json[i+2:i+6], 16)))
                        i += 6
                    except (ValueError, IndexError):
                        result.append('\\u')
                        i += 2
                else:
                    # Incomplete unicode escape — stop, wait for next delta
                    break
            else:
                result.append('\\')
                i += 1
            continue
        elif ch == '"':
            # End of JSON string value
            break
        else:
            result.append(ch)
        i += 1

    return ''.join(result)


# ============================================================================
# Async OpenAI Client Pool
# ============================================================================
_async_clients: Dict[str, AsyncOpenAI] = {}


def _parallel_bash(call) -> bool:
    """May this parsed tool call `(tc, name, args, command)` join a parallel
    group? Only a well-formed execute_bash: edit_file must see every earlier
    command finished (and the next command must see its edit), so it is a
    barrier, as is anything malformed or unknown."""
    _tc, name, args, _cmd = call
    return (name == "execute_bash" and isinstance(args, dict)
            and "_malformed_arguments" not in args)


def _unknown_tool_response(func_name: str) -> str:
    return json.dumps({
        "exit_code": -1, "stdout": "",
        "stderr": unknown_tool_message(func_name),
    }, ensure_ascii=False)


class _RenamingClient(AsyncOpenAI):
    """Sends `max_completion_tokens` where callers say `max_tokens` (ModelSpec.
    max_tokens_param). Here, at the last step, so that the loops, computer use
    and the shared compaction module all keep one spelling; `with_options`
    copies keep the class."""

    async def _prepare_options(self, options):
        options = await super()._prepare_options(options)
        body = options.json_data
        if isinstance(body, dict) and "max_tokens" in body:
            body = dict(body)
            body["max_completion_tokens"] = body.pop("max_tokens")
            options.json_data = body
        return options


def get_async_client(model_name: str) -> AsyncOpenAI:
    if model_name in _async_clients:
        return _async_clients[model_name]
    api_key = config.models_key.get(model_name)
    base_url = config.models_api.get(model_name)
    spec = MODEL_SPECS.get(model_name)
    if not api_key or not base_url:
        # Shown as is in the chat: the first message of a new install with an
        # unfilled .env ends here, so name what to fill in.
        what = (spec.api_key_env if spec and not api_key else
                "DRA_MODEL_BASE_URL" if spec and spec.api_key_env == "DRA_MODEL_API_KEY" else "base_url")
        raise ValueError(f"模型 {model_name} 还没配置：在 .env 里填 {what}，然后重启后端"
                         f"（bash stop.sh && bash start.sh）")
    cls = _RenamingClient if spec and spec.max_tokens_param == "max_completion_tokens" else AsyncOpenAI
    client = cls(api_key=api_key, base_url=base_url, timeout=config.request_timeout)
    _async_clients[model_name] = client
    logger.info(f"✅ AsyncOpenAI client initialized for {model_name}")
    return client


async def call_model_with_retries(client: AsyncOpenAI, deadline: float, label: str, **api_kwargs):
    """A sub-agent's or computer-use task's model round (non-streaming), within
    its time budget: `deadline` caps both each attempt and the waits between
    them. The last failure raises."""
    retries = RetryBudget(config.model_retry_max_wait)
    while True:
        timeout = httpx.Timeout(max(30.0, deadline - time.time()), connect=config.model_connect_timeout)
        try:
            return await client.with_options(max_retries=0, timeout=timeout).chat.completions.create(**api_kwargs)
        except Exception as e:
            plan = plan_retry(retries, e, deadline)
            if plan is None:
                raise
            reason, delay = plan
            logger.warning(f"{label}: model call failed ({reason}), retry {retries.attempt} "
                           f"in {delay:.0f}s: {type(e).__name__}: {e}")
            await asyncio.sleep(delay)


# ============================================================================
# Logging Utilities
# ============================================================================

def log_call(question, answer, history, pics_url, files_url, prior_files=None):
    current_month = time.strftime("%Y-%m")
    current_date_str = time.strftime("%Y-%m-%d")
    log_dir = f"{config.logdir}/{current_month}/{current_date_str}"
    os.makedirs(log_dir, exist_ok=True)
    filename = f"{time.strftime('%Y%m%d_%H%M%S')}.json"

    serializable_history = []
    for msg in history:
        if isinstance(msg, dict):
            serializable_history.append(msg)
        else:
            serializable_history.append(_message_to_dict(msg))
    # Base64 images ride in the message list every round — keep them out of
    # the JSON log (a few MB per image re-dumped each round otherwise).
    serializable_history = redact_data_urls(serializable_history)

    log_entry = {
        "time": time.strftime("%Y-%m-%d, %H:%M:%S"),
        "question": question, "answer": answer,
        "history": serializable_history,
        "pics_url": pics_url, "files_url": files_url,
    }
    if prior_files:
        log_entry["prior_files"] = prior_files

    with open(os.path.join(log_dir, filename), "w", encoding="utf-8") as f:
        json.dump(log_entry, f, ensure_ascii=False, indent=4)


# ============================================================================
# Message Utilities
# ============================================================================

def _message_to_dict(msg) -> dict:
    """Convert an OpenAI ChatCompletionMessage to a plain dict for serialization."""
    if isinstance(msg, dict):
        return msg
    d = {"role": msg.role}
    if hasattr(msg, 'content') and msg.content is not None:
        d["content"] = msg.content
    if hasattr(msg, 'reasoning_content') and msg.reasoning_content:
        d["reasoning_content"] = msg.reasoning_content
    if hasattr(msg, 'tool_calls') and msg.tool_calls:
        d["tool_calls"] = [
            {
                "id": tc.id,
                "type": tc.type,
                "function": {
                    "name": tc.function.name,
                    "arguments": tc.function.arguments,
                }
            }
            for tc in msg.tool_calls
        ]
    if hasattr(msg, 'tool_call_id') and msg.tool_call_id:
        d["tool_call_id"] = msg.tool_call_id
    return d


def _get_reasoning_content(msg) -> str:
    """Extract reasoning_content from a message (dict or object)."""
    if isinstance(msg, dict):
        return msg.get("reasoning_content", "") or ""
    return getattr(msg, "reasoning_content", "") or ""


# ============================================================================
# Context-window management
# ============================================================================

# The estimate/split/compaction machinery lives in context_compaction.py; only
# the API's own "your prompt is too long" detection is needed here, as the
# last-resort signal that the meter's projection was too optimistic.
_CONTEXT_ERR_RE = re.compile(
    r"maximum context length|context[ _]length|context window|too many tokens"
    r"|prompt is too long|reduce the length",
    re.IGNORECASE,
)


def is_context_length_error(e: Exception) -> bool:
    return bool(_CONTEXT_ERR_RE.search(str(e)))


def _build_api_kwargs(model_name: str, messages: List, enable_thinking: bool = True,
                      stream: bool = False, max_tokens: Optional[int] = None,
                      tool_choice: Optional[str] = None,
                      reasoning_effort: Optional[str] = None) -> dict:
    """Build kwargs for the OpenAI chat.completions.create call.

    tool_choice="none" is used for the final summary round after the tool
    budget is exhausted — tools stay declared (history contains tool messages)
    but the model is barred from calling them. `reasoning_effort` only
    reaches a model that has the knob (config.thinking_kwargs).
    """
    kwargs = {
        "model": model_name,
        "messages": messages,
        "tools": TOOLS_DEFINITION,
    }

    if tool_choice:
        kwargs["tool_choice"] = tool_choice

    if max_tokens:
        kwargs["max_tokens"] = max_tokens

    if stream:
        kwargs["stream"] = True
        # Ask for a final usage-only chunk — without it, streaming responses
        # carry no token accounting at all.
        kwargs["stream_options"] = {"include_usage": True}

    if model_name in THINKING_MODELS:
        kwargs.update(thinking_kwargs(model_name, enable_thinking, reasoning_effort))

    return kwargs




# ============================================================================
# Unified Agent Loop (Priority 3)
# ============================================================================

class AgentLoop:
    """Unified agent execution shared by streaming and non-streaming paths.

    Common setup, tool execution, and finalization live here. The two public
    methods — run_stream() and run_nonstream() — differ only in how they call
    the LLM API and how they deliver results.
    """

    # The turn's MCP connectors (set in __init__). A class default so a loop
    # built without __init__ (tests drive prepare() on a bare instance) has none.
    mcp: Optional["mcp_mod.McpContext"] = None

    def __init__(
        self,
        user_question: str,
        history: List,
        model_name: str = config.model_name,
        max_tool_calls: int = config.max_tool_calls,
        file_name: Optional[List[str]] = None,
        prior_files: Optional[Dict[str, str]] = None,
        conversation_id: Optional[str] = None,
        restore_snapshot_key: Optional[str] = None,
        snapshot_cb=None,
        desktop_restore_key: Optional[str] = None,
        desktop_snapshot_cb=None,
        include_history: bool = True,
        human_broker: Optional[HumanRequestBroker] = None,
        restore_overlay: Optional[Dict[str, str]] = None,
        steer_queue: Optional[SteerQueue] = None,
        project_bundle: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        memory: Optional["memory_mod.MemoryContext"] = None,
        skills: Optional["skills_mod.SkillsContext"] = None,
        mcp: Optional["mcp_mod.McpContext"] = None,
        turn_context: Optional[str] = None,
    ):
        self.user_question = user_question
        # This turn's MCP connectors (None: none) — listed in the prompt,
        # written to /tmp/dra_mcp/servers.json for `dra-mcp`.
        self.mcp = mcp
        # This turn's skills (None: none). Mirrored into skills/ read-only;
        # the ones the user picked ride the question below (invoke_note).
        self.skills = skills
        # This turn's memory (None: off / no owner). Mirrored into memories/
        # read-only; edit_file on memories/… is routed to memory.apply_edit.
        self.memory = memory
        # Saved memory writes this turn (scheduled run records count them);
        # the newest one rides the matching tool_resp event so the UI can
        # offer 撤销 on that row.
        self.memory_writes: List[Dict[str, Any]] = []
        # Per-turn Javis state (dra-notify count; the model and thinking depth
        # a `dra-task start` hands on to its task) — javis.tool_call.
        self._javis_turn: Dict[str, Any] = {"model": model_name, "effort": reasoning_effort}
        # Set in prepare(): this turn is Javis's main line (no desktop there).
        self._in_mainline = False
        self._pending_memory_write: Optional[Dict[str, Any]] = None
        # dra-look previews (/api/look-image URLs) of the current tool call.
        # Streaming only (set in run_stream): they ride the tool_resp event and
        # its persisted segment — never the model's tool message.
        self._look_previews_enabled = False
        self._look_previews: List[str] = []
        # The turn's process, saved as it goes (turn_checkpoints.py); set by
        # stream_qa, None for most conversations.
        self.checkpoint = None
        # A `dra-schedule propose` of the current tool call (the 定时任务草稿
        # card). UI-only like `memory`: it rides the tool_resp event and its
        # persisted segment, never the model's tool message.
        self._pending_schedule: Optional[Dict[str, Any]] = None
        # Host path of this conversation's project zip (None: not in a
        # project, or a project with no files) — mirrored into project/.
        self.project_bundle = project_bundle
        # Whether the streaming `complete` event carries the full message list.
        # Detached (conversation-backed) runs drop it: it is every tool output
        # of the turn (MBs), buffered for the run's lifetime and unused by the
        # web UI. Connection-bound API callers keep it — it is how they carry
        # multi-turn history.
        self.include_history = include_history
        self.model_name = model_name
        # Thinking depth for models with the knob (None → the model's own
        # default; ignored by models without one).
        self.reasoning_effort = reasoning_effort or default_reasoning_effort(model_name)
        self.max_tool_calls = max_tool_calls
        self.file_name = file_name
        self.prior_files = prior_files
        self.conversation_id = conversation_id
        self.restore_snapshot_key = restore_snapshot_key
        # Files of earlier turns whose snapshot was not saved ({path: url}),
        # laid over the restored (older) snapshot — merge_unsaved_manifest.
        self.restore_overlay = restore_overlay or {}
        # async (key, manifest) → persist a new snapshot; called as
        # (None, None, overlay={path: {url, meta}}) to record that this turn's
        # workspace is NOT in a snapshot (before the answer goes out, and again
        # if the snapshot fails): the older snapshot stays the restore point,
        # with this turn's deliverables laid over it next turn.
        self.snapshot_cb = snapshot_cb
        # The workspace listing recorded at turn end (a paused e2b workspace's
        # backup compares it with the last backup's, §P3.27 P3).
        self._last_listing: Optional[Dict[str, Any]] = None
        self.messages = list(history)
        # turn_context: the Javis main line's per-turn state (javis_turn_context),
        # after the question so the system prompt and history stay a stable
        # prefix across turns (prompt cache). Never persisted.
        self.messages.append({"role": "user",
                              "content": user_question + skills_mod.invoke_note(skills)
                              + (f"\n\n{turn_context}" if turn_context else "")})
        # Everything up to and including this turn's question is never
        # compacted; only this turn's tool rounds after it are.
        self._turn_head_len = len(self.messages)
        self.ctx_meter = ContextMeter(model_name, config.max_tokens)
        # Audit trail of this turn's compactions (metadata, no note text —
        # the notes live in the DB and in the SSE events). Reported to
        # connection-bound callers and mirrored into the sub-agent logs.
        self.compaction_log: List[Dict[str, Any]] = []

        self.ctx = SharedSandboxContext()
        # Docker backend: the workspace directory this turn's container mounts.
        self.ctx.conversation_id = conversation_id
        # e2b: a conversation's workspace is its one sandbox, paused between
        # turns (javis.md §P3.27) — only for a turn whose key gets stored
        # (snapshot_cb), else nothing would ever resume it.
        self.ctx.persistent = bool(conversation_id and snapshot_cb) and e2b_persist.enabled()
        if self.ctx.persistent and e2b_persist.is_key(restore_snapshot_key):
            self.ctx.persist_key = restore_snapshot_key
        # Skill credentials (phase 3): injected by the egress proxy for their
        # hosts only — never into the sandbox — and scrubbed from any output
        # that echoes them (unregistered again in ctx.cleanup).
        # MCP connector credentials ride the same proxy rules (a skill wins
        # on the same host + header).
        self.ctx.extra_network_rules = mcp_mod.merge_rules(
            skills_mod.network_rules(skills), mcp_mod.network_rules(mcp))
        # A read-only (unattended Javis) turn: its credentialed connectors go
        # only through the host's MCP relay, which forwards read-only calls
        # (javis.md §P3.25). No proxy rule may carry a credential to their
        # hosts — not even a skill's for the same host.
        self.ctx.mcp_relay_token = mcp_relay.register(mcp.relay) if mcp and mcp.relay else None
        for host in {mcp_mod.host_of(r["url"]) for r in (mcp.relay if mcp else [])}:
            for h in [h for h in self.ctx.extra_network_rules if h.lower() == host.lower()]:
                logger.warning(f"Read-only turn: no credential rule for {h} (its connector is relayed)")
                del self.ctx.extra_network_rules[h]
        self.ctx.runtime_secrets = (skills_mod.secret_values(skills) + mcp_mod.secret_values(mcp)
                                    + ([self.ctx.mcp_relay_token] if self.ctx.mcp_relay_token else []))
        for value in self.ctx.runtime_secrets:
            register_runtime_secret(value)
        # (skill, picked|read|run) this turn → skill_usage at the end.
        self._skill_uses: set = {(n, "picked") for n in (skills.invoked if skills else [])}
        # Run-level human-interaction broker (dra-ask / desktop ask-human).
        # The disabled default is deliberate: a non-streaming or
        # connection-bound run has no answer endpoint, so parking would only
        # hang until the timeout. stream_qa passes the Run's available broker.
        self.human = human_broker or HumanRequestBroker(available=False)
        # Turn-scoped desktop sandbox for computer use (lazy — created only
        # when a dra-desktop / dra-computer-use call actually runs). Cleaned
        # up with the code sandbox via `async with self.ctx, self.dctx`.
        self.dctx = DesktopContext(human=self.human)
        # Messages the user sends mid-run (steering.py) — the Run's queue for
        # a detached streaming run, a disabled one otherwise.
        self.steer = steer_queue or SteerQueue(available=False)
        # This turn's background sub-agents. Lambdas, not bound values: tests
        # (and nothing else) swap `self.ctx` after construction.
        self.bg = BackgroundAgents(
            ensure_sandbox=lambda: self.ctx.ensure_sandbox(),
            envs=lambda: self.ctx.sandbox_envs,
            read_only_dirs=lambda: self.ctx.excluded_root_dirs,
            on_usage=lambda u: self._accumulate_usage(u, observe_context=False),
            on_exec_result=self._absorb_exec_result,
            bridge=lambda: self.bridge,
        )
        # Live sub-agent trajectories, per main-agent tool call. Off unless the
        # streaming loop turns it on (subagent_trace.py).
        self.traces = subagent_trace.TraceHub()
        # Host sub-agent mode: `dra-subagent` in a command is served over the
        # bridge (subagent_bridge.py). Inert in sandbox mode.
        self.bridge = subagent_bridge.SubagentBridge()
        self.desktop_restore_key = desktop_restore_key
        self.desktop_snapshot_cb = desktop_snapshot_cb
        self.aclient = get_async_client(model_name)
        self.enable_thinking = model_name in THINKING_MODELS

        # Accumulated state
        self.pics_url: List[str] = []
        self.files_url: Dict[str, str] = {}
        self.search_count = 0
        self.start_time = 0.0
        # Per-turn token accounting, summed over every model round (each round
        # re-sends the full history, so the totals reflect the turn's real cost)
        # plus whatever the in-sandbox sub-agents report back.
        self.token_usage = {
            "prompt_tokens": 0, "completion_tokens": 0,
            "total_tokens": 0, "cached_tokens": 0, "image_tokens": 0,
        }
        # Vision: the images in context (uploads pinned, dra-look images in a
        # rolling window — images ride every model round) and the images
        # produced by the dra-look call being executed right now, waiting to
        # be folded into its tool message (see _tool_message_content).
        self.vision = VisionWindow()
        self._pending_attach_images: List[dict] = []
        # dra-desktop screenshots: their own rolling window (like the CU
        # loop's), outside VisionWindow — each is stale after the next action
        # (a 5-frame window, not the 20-image dra-look one).
        self._pending_desktop_images: List[dict] = []
        self._desktop_image_ids: set = set()
        # Desktop UI state last emitted over SSE (streaming path only): the
        # live VNC stream URL — carries its password, a credential, so it
        # rides the desktop_stream event over the owner's connection only and
        # is NEVER persisted into segments/messages/share — whether a human
        # takeover is active, and which ask-human request is pending.
        self._interaction_emitted: Dict[str, Any] = {
            "url": None, "takeover": False, "human": None, "human_kind": None}
        self._last_todo = ""
        self._todo_dirty = False  # set once the *agent* modifies TODO.md
        self._workspace_files: Optional[Dict[str, Any]] = None  # latest scan
        self._ws_emitted: Optional[Dict[str, Any]] = None       # last emitted
        # Context-length 400s recovered in a row (see _recover_context_overflow):
        # the meter's projection is an estimate, and the API is the authority.
        self._ctx_recovery = 0
        self.run_error: Optional[str] = None  # why the turn failed, if it did

    async def prepare(self):
        """Initialize workspace, restore files, upload user files."""
        self.start_time = time.time()
        # The desktop (if it is ever created this turn) restores the previous
        # turn's browser session right after its own creation.
        if self.desktop_restore_key:
            self.dctx.set_restore_key(self.desktop_restore_key)
        await self.ctx.initialize_workspace(self.user_question)

        if getattr(self.ctx, "persist_key", None):
            # A paused e2b workspace (§P3.27): resuming it IS the restore.
            await self.ctx.ensure_sandbox()
            if getattr(self.ctx, "workspace_lost", False):
                note = await self._restore_workspace_backup()
                q = self.messages[self._turn_head_len - 1]
                if isinstance(q.get("content"), str):
                    q["content"] += "\n\n" + note
        elif e2b_persist.is_key(self.restore_snapshot_key):
            pass   # an e2bsbx key with pause/resume off: nothing to restore from
        elif self.restore_snapshot_key:
            restored = await self.ctx.restore_snapshot(self.restore_snapshot_key)
            if not restored and self.prior_files:
                logger.warning("Snapshot restore failed — falling back to per-file restore")
                await self.ctx.restore_prior_files(self.prior_files, self.conversation_id)
            elif restored and self.restore_overlay:
                # The snapshot predates turns whose own snapshot failed: put
                # their deliverables (and uploads) back at their current state.
                logger.info(f"🔄 Snapshot is stale — overlaying {len(self.restore_overlay)} newer files")
                await self.ctx.restore_prior_files(self.restore_overlay, self.conversation_id)
        elif self.prior_files:
            await self.ctx.restore_prior_files(self.prior_files, self.conversation_id)

        # Javis main line: TODO.md is this turn's plan, not a journal of the
        # whole never-ending conversation (after the restore, which would put
        # the old one back). Best effort: on failure the old file stays.
        if self.conversation_id:
            try:
                from javis import javis
                if await javis.is_mainline_id(self.conversation_id):
                    self._in_mainline = True
                    await self.ctx.reset_todo(self.user_question)
            except Exception as e:
                logger.warning(f"Main-line TODO.md reset for {self.conversation_id} failed: {e}")
            # Its workspace: scratch and reading copies go by age (javis_workspace.py).
            if self._in_mainline and javis_workspace.due(self.conversation_id):
                try:
                    removed = (await self.ctx.run_housekeeping(javis_workspace.sweep_script())).splitlines()
                    if removed:
                        logger.info(f"🧹 Main-line sweep removed {len(removed)} files: {', '.join(removed[:10])}")
                except Exception as e:
                    logger.warning(f"Main-line sweep for {self.conversation_id} failed: {e}")

        # After the restore (the latest project version must win over any
        # copy a snapshot carried), before this turn's uploads.
        if self.project_bundle:
            if not await self.ctx.install_project_bundle(self.project_bundle):
                # The system prompt already listed the files — tell the model
                # they are not there instead of letting it hunt for them.
                q = self.messages[self._turn_head_len - 1]
                if isinstance(q.get("content"), str):
                    q["content"] += "\n\n" + PROJECT_FILES_MISSING_NOTE.format(dir=config.sandbox_project_dir)

        # Memory mirror — only when there is something to read; an empty
        # memory costs no round trip (the first write installs it).
        if self.memory and self.memory.files:
            await self.ctx.install_memory_mirror(memory_mod.build_mirror_zip(self.memory))

        # Skills mirror (the prompt already listed them — say so if missing).
        if self.skills and self.skills.skills:
            zip_bytes = await asyncio.to_thread(skills_mod.build_mirror_zip, self.skills)
            if not await self.ctx.install_skills_mirror(zip_bytes):
                q = self.messages[self._turn_head_len - 1]
                if isinstance(q.get("content"), str):
                    q["content"] += "\n\n" + SKILLS_MISSING_NOTE.format(dir=config.sandbox_skills_dir)

        # MCP connectors: the list `dra-mcp` reads (no credentials in it —
        # the egress proxy adds those). The prompt already listed them.
        if self.mcp and self.mcp.servers:
            # OAuth access tokens are refreshed shortly before they expire for
            # as long as the turn runs (sub-agents included — the proxy rule
            # is the sandbox's); cancelled in ctx.cleanup.
            if mcp_mod.needs_refresh(self.mcp):
                async def _apply(host, header, value, old, _ctx=self.ctx):
                    await _ctx.set_network_header(host, header, value, replaces=old)

                def _relayed(value, _ctx=self.ctx):
                    # A relayed connector's refreshed token (§P3.25): no proxy
                    # rule to swap, but the redactor must know it.
                    register_runtime_secret(value)
                    _ctx.runtime_secrets.append(value)
                self.ctx.side_tasks.append(asyncio.create_task(mcp_mod.keep_fresh(self.mcp, _apply, _relayed)))
            if not await self.ctx.install_mcp_config(mcp_mod.sandbox_config(self.mcp, self.ctx.mcp_relay_token)):
                q = self.messages[self._turn_head_len - 1]
                if isinstance(q.get("content"), str):
                    q["content"] += "\n\n" + MCP_MISSING_NOTE

        await self._install_turn_records()
        await self._install_handover()

        if self.file_name:
            sbx = await self.ctx.ensure_sandbox()
            image_parts: List[dict] = []
            vision_skipped: List[str] = []
            for f in self.file_name:
                # Defense in depth: the endpoint already sanitizes, but this is
                # the code that turns a name into a host-disk read, so re-check.
                safe = safe_filename(f)
                if not safe:
                    logger.warning(f"Skipping upload with unsafe filename: {f!r}")
                    continue
                # Strip the /upload random prefix: it exists only to isolate
                # files on the host disk.  The sandbox and everything downstream
                # (agent, file cards, OSS keys) should see the natural name.
                display_name = strip_upload_prefix(safe)
                # All user uploads land in a dedicated `upload/` folder so the
                # agent has one obvious place to look. The relative path is also
                # the files_url key, so prior_files restore puts it back in the
                # same folder on later turns (restore writes to /home/user/<key>).
                sandbox_rel = f"{config.sandbox_upload_dir}/{display_name}"
                try:
                    local_path = os.path.join(config.upload_file_path, safe)
                    # Vision: attach real images straight onto this turn's user
                    # message (magic-byte sniff — the extension is never
                    # trusted). The original file still goes to the sandbox
                    # byte-for-byte, so non-vision processing is unaffected.
                    is_image, data_url = await asyncio.to_thread(
                        self._encode_upload_for_vision, local_path)
                    part = image_part(data_url) if data_url else None
                    if part is not None and self.vision.pin(part):
                        image_parts.append(part)
                    elif is_image:
                        vision_skipped.append(display_name)
                    # 1) Upload to sandbox under upload/<display name>
                    await asyncio.to_thread(_write_local_file_to_sandbox, sbx, sandbox_rel, local_path)
                    logger.info(f"📤 Uploaded {sandbox_rel} to sandbox")
                    # 2) Keep a PRIVATE copy for the prior_files fallback
                    #    restore (the snapshot normally carries upload/). Its
                    #    URL is an identifier the restore presigns, never a
                    #    public link — these are the user's own documents.
                    # (A local workspace keeps upload/ itself — no copy needed.)
                    if _cloud_enabled() and not docker_sandbox.enabled():
                        key = new_upload_key(self.conversation_id, display_name)
                        await asyncio.to_thread(put_private_object, key, path=local_path)
                        self.files_url[sandbox_rel] = private_object_url(key)
                        logger.info(f"🔒 Stored {sandbox_rel} privately: {key}")
                except Exception as e:
                    logger.error(f"Upload failed {display_name}: {e}")

            # Attach the collected images to this turn's user message (the one
            # appended in __init__): plain string content becomes an OpenAI
            # content-parts list. Skipped images are *named* in the text so
            # the model knows they exist and can react (e.g. ask the user to
            # re-upload smaller, or process them in the sandbox instead).
            if image_parts or vision_skipped:
                for i in range(len(self.messages) - 1, -1, -1):
                    m = self.messages[i]
                    if isinstance(m, dict) and m.get("role") == "user" \
                            and isinstance(m.get("content"), str):
                        text = m["content"]
                        if vision_skipped:
                            text += "\n\n" + "\n".join(
                                VISION_SKIP_NOTE.format(
                                    name=n,
                                    budget=round(self.vision.pin_max_bytes / (1024 * 1024), 1),
                                ) for n in vision_skipped)
                        m["content"] = [{"type": "text", "text": text}] + image_parts
                        break

        await self._prime_todo_baseline()
        # Last: its scan is the baseline — nothing restored or mirrored above
        # is one of this turn's results.
        await self.ctx.start_deliverable_uploads()

    def _encode_upload_for_vision(self, local_path: str):
        """Blocking helper for prepare(): decide whether an upload is a real
        image (magic bytes) and encode it into a base64 data URL (the caller
        pins it into the vision window, which may still refuse it). Returns
        (is_image, data_url_or_None) so the caller can name the skipped
        images in the user message instead of silently dropping them.
        Runs entirely off the event loop (file I/O + PIL decode)."""
        try:
            with open(local_path, "rb") as fh:
                head = fh.read(16)
            if not sniff_image_mime(head):
                return False, None
            size = os.path.getsize(local_path)
            if size > config.vision_decode_max_bytes or not self.vision.can_pin():
                return True, None
            with open(local_path, "rb") as fh:
                raw = fh.read()
        except OSError:
            return False, None
        return True, encode_image_data_url(raw)

    def _without_managed_dirs(self, files: Dict[str, Any]) -> Dict[str, Any]:
        """Drop the dirs this turn manages itself (the project mirror) from
        the live workspace tree — they are not in the snapshot either, so the
        workspace panel could not serve them after the turn."""
        prefixes = tuple(f"{d}/" for d in self.ctx.excluded_root_dirs)
        if not prefixes:
            return files
        return {k: v for k, v in files.items() if not k.startswith(prefixes)}

    def _absorb_exec_result(self, exec_result: Dict[str, Any]) -> None:
        """Fold a sandbox call's side effect (the live workspace tree) into
        the turn — shared by bash and edit_file. Deliverables are not here:
        the call's scan already queued them with ctx.uploader, and their URLs
        join files_url once, at turn end (_finish_deliverables)."""
        if exec_result.get('workspace_files'):
            self._workspace_files = self._without_managed_dirs(exec_result['workspace_files'])

    async def execute_edit(self, args: Dict[str, Any]) -> str:
        """Run one edit_file call. Returns the same JSON tool response shape as
        a bash command. No marker extraction: an edit runs nothing in the
        sandbox, and a viewed file that happens to contain a `__DRA_*__` line
        must not dispatch anything."""
        rel = memory_mod.memory_rel_of(args.get("path"))
        if rel is not None:
            return await self._execute_memory_edit(args, rel)
        if args.get("action") == "view":
            m = re.match(r"(?:/home/user/)?skills/([a-z0-9-]+)/SKILL\.md$", str(args.get("path") or ""))
            if m:
                self._note_skill_uses([(m.group(1), "read")])
        sbx = await self.ctx.ensure_sandbox()
        exec_result = await edit_file_async(
            sbx, args, read_only_dirs=self.ctx.excluded_root_dirs)
        self._absorb_exec_result(exec_result)
        return _render_tool_result(exec_result.get("exit_code", -1),
                                   exec_result.get("stdout") or "",
                                   exec_result.get("stderr") or "")

    def _note_skill_uses(self, uses) -> None:
        """Count only this turn's skills — a workspace dir that happens to be
        called skills/ (moved aside on install) is not a skill."""
        if not self.skills:
            return
        names = {s.name for s in self.skills.skills}
        self._skill_uses.update((n, k) for n, k in uses if n in names)

    async def _record_skill_usage(self, ok: bool) -> None:
        """One row per (skill, kind) of the turn, with its outcome. Never
        raises — statistics must not fail a turn."""
        if not self.skills or not self.skills.owner or not self._skill_uses:
            return
        try:
            await db_add_skill_usage(self.skills.owner, self.conversation_id,
                                     sorted(self._skill_uses), ok)
        except Exception as e:
            logger.warning(f"Skill usage not recorded: {e}")

    async def _execute_memory_edit(self, args: Dict[str, Any], rel: str) -> str:
        """edit_file on memories/…: the DB is the store (memory.apply_edit),
        the sandbox mirror is written through so the rest of the turn reads
        the new version."""
        result, write = await memory_mod.apply_edit(self.memory, args, rel)
        if write:
            await self.ctx.write_memory_file(
                write["scope"], write["name"], write["content"],
                memory_mod.build_mirror_zip(self.memory))
            info = {k: write[k] for k in ("file_id", "revision_id", "scope", "name", "path", "created")}
            self.memory_writes.append(info)
            self._pending_memory_write = info
            user_events.publish(self.memory.user_id, "memories")
        return _render_tool_result(result.get("exit_code", -1),
                                   result.get("stdout") or "", result.get("stderr") or "")

    def _take_memory_write(self) -> Optional[Dict[str, Any]]:
        info, self._pending_memory_write = self._pending_memory_write, None
        return info

    def _take_look_previews(self) -> List[str]:
        urls, self._look_previews = self._look_previews, []
        return urls

    async def _store_look_previews(self, parts: List[dict]) -> List[str]:
        """Keep a copy of what this dra-look showed the model, for the user.

        The model gets the image as base64 inside its tool message, which never
        leaves the host; the user only saw `[image attached: …]`. So the exact
        JPEG the model saw is kept privately (preview_store: the private
        bucket, or this host's disk without OSS) and its /look-image URL
        rides the tool_resp event. Cosmetic: a failed store only loses the
        preview, never the look.
        """
        if not (self._look_previews_enabled and self.conversation_id):
            return []
        conv_id = self.conversation_id

        async def store(part: dict) -> Optional[str]:
            try:
                url = part["image_url"]["url"]
                raw = base64.b64decode(url.split(",", 1)[1])
                name = new_look_image_name()
                await asyncio.to_thread(preview_store.put, look_image_key(conv_id, name), raw)
                return look_image_url(conv_id, name)
            except Exception as e:
                logger.warning(f"dra-look preview store failed: {e}")
                return None

        urls = await asyncio.gather(*(store(p) for p in parts))
        return [u for u in urls if u]

    def _dispatch(self, sbx, bash_cmd: str, tool_index: Optional[int] = None):
        """The sandbox half of a bash tool call (the slow part): run the
        command through subagent_host.dispatch_bash and return its raw result.
        Touches no per-call loop state, so several can run at once — see
        `_prestart_bash`. `tool_index`: the call's number — sub-agents it
        starts report their steps into that call's trace."""
        return subagent_trace.under(self.traces.link(tool_index), lambda: subagent_bridge.using(
            self.bridge, lambda: dispatch_bash(
                sbx, bash_cmd, timeout=_get_command_timeout(bash_cmd),
                envs=self.ctx.sandbox_envs,
                read_only_dirs=self.ctx.excluded_root_dirs,
            )))

    async def _prestart_bash(self, cmds: Dict[int, str],
                             tool_indices: Optional[Dict[int, int]] = None) -> Dict[int, "asyncio.Future"]:
        """Start the sandbox half of several bash calls of ONE model round at
        once (key → command; returns key → future of the raw result).

        Only the dispatch runs concurrently. Everything after it — marker
        handling, dra-look images, dra-ask / desktop waits, the tool message —
        still happens one call at a time, in order, in `execute_tool`: that is
        where the per-call loop state lives (pending images, look previews,
        the human broker). The sandbox is ensured once, BEFORE the fan-out:
        `ensure_sandbox` has no lock, and concurrent first calls would each
        create one.
        """
        sbx = await self.ctx.ensure_sandbox()
        idx = tool_indices or {}
        return {k: asyncio.ensure_future(self._dispatch(sbx, c, idx.get(k))) for k, c in cmds.items()}

    async def execute_tool(self, bash_cmd: str,
                           dispatched: Optional["asyncio.Future"] = None,
                           tool_index: Optional[int] = None) -> str:
        """Run a bash command in the sandbox. Returns JSON tool response string.

        Goes through subagent_host.dispatch_bash: in "host" sub-agent mode it
        runs `dra-subagent` invocations on the backend (LLM loop here, bash
        still in this sandbox); otherwise — and for every other command — it
        is the plain sandbox shell. The `__DRA_*__` markers the sandbox tools
        print are handled below either way. `dispatched`: the command was
        already started by `_prestart_bash` (a parallel round) — await that
        instead of running it again.
        """
        sbx = await self.ctx.ensure_sandbox()
        if dispatched is not None:
            exec_result = await dispatched
        else:
            exec_result = await self._dispatch(sbx, bash_cmd, tool_index)
        self._absorb_exec_result(exec_result)
        self._note_skill_uses(skills_mod.skill_uses(bash_cmd))
        # Host-mode sub-agents ran their own model rounds on this host: their
        # spend comes back on the result (in-sandbox ones report it through
        # __DRA_USAGE__ markers, folded below).
        # Child spend: fold it, but never let it re-anchor this loop's
        # context meter (see _accumulate_usage).
        if exec_result.get('token_usage'):
            self._accumulate_usage(exec_result['token_usage'], observe_context=False)

        stdout_raw = exec_result.get("stdout") or ""
        stderr_raw = exec_result.get("stderr") or ""
        # Markers are pulled out of the RAW streams — before the truncation
        # below, which would otherwise eat a marker off the end of a chatty
        # command — and from BOTH streams, since `cmd 2>&1` moves stderr into
        # stdout. Neither kind ever reaches the model.
        stdout_raw, out_usage = extract_usage_markers(stdout_raw)
        stderr_raw, err_usage = extract_usage_markers(stderr_raw)
        for u in out_usage + err_usage:
            # Child spend: fold it, but never let it re-anchor this loop's
            # context meter (see _accumulate_usage).
            self._accumulate_usage(u, observe_context=False)
        stdout_raw, out_look = extract_look_markers(stdout_raw)
        stderr_raw, err_look = extract_look_markers(stderr_raw)
        look_notes = await self._attach_looked_images(sbx, out_look + err_look)
        # dra-ask: the stub only parsed the question — the wait happens HERE,
        # because only this process faces the browser. The same command gate
        # applies (a page containing a forged marker must not pop a question).
        # The stub returns before the answer exists, so a compound command
        # would run its follow-ups against a question that was never asked:
        # reject anything that is not one lone `dra-ask …`.
        if _command_invokes_tool(bash_cmd, "dra-ask"):
            stdout_raw, out = extract_ask_markers(stdout_raw)
            stderr_raw, err = extract_ask_markers(stderr_raw)
            ask_markers = out + err
            ok, reason = ask_command_is_standalone(bash_cmd)
            if ok and len(ask_markers) > 1:
                ok, reason = False, "multiple dra-ask invocations"
            if not ok:
                logger.warning(
                    f"dra-ask rejected ({reason}): {bash_cmd[:300]}")
                # The rest of the line already ran: keep its output (minus
                # the markers), so the agent is not left blind to it.
                rejection = _ask_rejection_text(reason)
                return _render_tool_result(
                    2, stdout_raw,
                    rejection + ("\n\n" + stderr_raw if stderr_raw else ""),
                    look_notes)
            if ask_markers:
                return await self._dispatch_ask(ask_markers[0], look_notes)
        # `dra-subagent … --background`: the CLI only validated its arguments;
        # the job is started HERE (it belongs to the turn, not the command).
        # Gated on the command like every dispatched marker. Several starts in
        # one command are fine — nothing after them waits on their output.
        if _command_invokes_tool(bash_cmd, "dra-subagent"):
            stdout_raw, out = extract_bg_agent_markers(stdout_raw)
            stderr_raw, err = extract_bg_agent_markers(stderr_raw)
            started = []
            for m in out + err:
                started.append(await self.bg.start(
                    str(m.get("name") or ""), str(m.get("task") or ""),
                    context=m.get("context") if isinstance(m.get("context"), str) else None,
                    timeout=m.get("timeout") if isinstance(m.get("timeout"), int) else None,
                    trace_link=self.traces.link(tool_index)))
            if started:
                stdout_raw = "\n".join(([stdout_raw] if stdout_raw else []) + started)
        # dra-agents: the jobs live here, so the answer is produced here and
        # REPLACES the stub's output. A lone command only (like dra-ask): the
        # stub returns at once, so a chained follow-up would run first.
        if _command_invokes_tool(bash_cmd, "dra-agents"):
            stdout_raw, out = extract_agents_markers(stdout_raw)
            stderr_raw, err = extract_agents_markers(stderr_raw)
            if out or err:
                ok, reason = command_is_standalone(bash_cmd, "dra-agents")
                if not ok or len(out + err) > 1:
                    return _render_tool_result(
                        2, stdout_raw,
                        f"dra-agents must be a standalone command ({reason or 'one call'}); "
                        "run it on its own, then use its output in the next command.",
                        look_notes)
                return _render_tool_result(0, await self._dispatch_agents((out + err)[0], tool_index),
                                           look_notes=look_notes)
        # dra-notify / dra-later (Javis main line): notices and timers live on
        # the host, so the work happens HERE and REPLACES the stub's output.
        # A marker counts only for the tool the command actually invokes, and
        # only as a lone command (the stub returns before anything is done).
        for jtool, jcmd in JAVIS_TOOLS.items():
            if not _command_invokes_tool(bash_cmd, jcmd):
                continue
            stdout_raw, out = extract_javis_markers(stdout_raw)
            stderr_raw, err = extract_javis_markers(stderr_raw)
            marks = [m for m in out + err if m.get("tool") == jtool]
            if not marks:
                continue
            ok, reason = command_is_standalone(bash_cmd, jcmd)
            if not ok or len(marks) > 1:
                return _render_tool_result(
                    2, stdout_raw,
                    f"{jcmd} must be a standalone command ({reason or 'one call'}); nothing was done. "
                    "Run it on its own.", look_notes)
            code, text = await self._dispatch_javis(marks[0])
            return _render_tool_result(code, text if code == 0 else "",
                                       text if code != 0 else "", look_notes)

        # dra-schedule: a scheduled-task PROPOSAL. The backend re-validates it
        # and hands it to the UI as a card; only the user creates the task.
        # Gated and standalone like dra-agents: a page that prints the marker
        # must not put a card in front of the user.
        if _command_invokes_tool(bash_cmd, "dra-schedule"):
            stdout_raw, out = extract_schedule_markers(stdout_raw)
            stderr_raw, err = extract_schedule_markers(stderr_raw)
            if out or err:
                ok, reason = command_is_standalone(bash_cmd, "dra-schedule", allow_cd=True)
                if not ok or len(out + err) > 1:
                    return _render_tool_result(
                        2, stdout_raw,
                        f"dra-schedule must be a standalone command ({reason or 'one call'}); "
                        "it did nothing. Run one dra-schedule per command, on its own "
                        "(a long prompt goes in a file: --prompt-file).",
                        look_notes)
                code, text = await self._dispatch_schedule((out + err)[0])
                return _render_tool_result(code, stdout=text if code == 0 else "",
                                           stderr=text if code else "", look_notes=look_notes)
        # dra-desktop / dra-computer-use: the sandbox stubs only parsed their
        # arguments — the desktop is a second e2b sandbox this process owns,
        # so the work happens HERE and its result REPLACES the stub's output.
        # Only a command that actually INVOKES the tool may dispatch desktop
        # work. The marker is sandbox output — a fetched page, a search result
        # or an uploaded file that happens to contain the marker line would
        # otherwise drive the GUI whenever the agent cats it back out. The
        # check is on the COMMAND, which the agent composes and the user asked
        # for; the same recipe is what the stub requires anyway.
        desktop_markers, cu_markers = [], []
        if _command_invokes_tool(bash_cmd, "dra-desktop"):
            stdout_raw, out = extract_desktop_markers(stdout_raw)
            stderr_raw, err = extract_desktop_markers(stderr_raw)
            desktop_markers = out + err
        if _command_invokes_tool(bash_cmd, "dra-computer-use"):
            stdout_raw, out = extract_cu_markers(stdout_raw)
            stderr_raw, err = extract_cu_markers(stderr_raw)
            cu_markers = out + err
        if (desktop_markers or cu_markers) and self._in_mainline:
            # The desktop dies with the turn, and a hand-off parks the turn:
            # in the main line that is a QR code gone a second after "scan
            # it and tell me", or every reminder held for 15 minutes. GUI work
            # is a task's (javis.md §P3.21); nothing ran on any desktop.
            return _render_tool_result(
                2, stdout_raw,
                "The main line has no desktop; nothing was done. Browser / login / QR-code / form "
                "work goes to a task: `dra-task start --title \"…\" \"brief\"` — say in the brief which "
                "step needs the owner (e.g. scan a QR code to log in): the task hands them its desktop "
                "with `dra-desktop ask-human`, and the owner gets a notice that it is waiting.",
                look_notes)
        if desktop_markers or cu_markers:
            return await self._dispatch_desktop(sbx, desktop_markers, cu_markers,
                                                look_notes)

        # Too long for the context: save the whole stream in the sandbox and
        # name the file in the clipped text (head + tail).
        stdout_spill = await spill_tool_output(sbx, stdout_raw, "stdout")
        stderr_spill = await spill_tool_output(sbx, stderr_raw, "stderr")
        return _render_tool_result(exec_result.get("exit_code", -1),
                                   stdout_raw, stderr_raw, look_notes,
                                   stdout_spill=stdout_spill,
                                   stderr_spill=stderr_spill)

    async def _dispatch_javis(self, m: Dict[str, Any]):
        """Host side of dra-notify / dra-later (javis.tool_call)."""
        from javis import javis

        try:
            return await javis.tool_call(self.conversation_id, m, self._javis_turn)
        except Exception as e:
            logger.error(f"Javis tool call failed: {e}")
            return 1, f"[error] {redact_secrets(str(e))[:300]}"

    def schedule_proposals_available(self) -> bool:
        """A proposal needs someone to confirm it: a conversation-backed run
        with a live UI. Scheduled fires (unattended — a task must not breed
        tasks) and API / non-streaming calls have no available broker."""
        return bool(self.conversation_id and self.human.available)

    async def _dispatch_schedule(self, m: Dict[str, Any]) -> Tuple[int, str]:
        """Answer one `dra-schedule` call: `list` reads the conversation
        owner's tasks; `propose` validates a proposal and queues its card.
        Returns (exit_code, text for the model). The marker is sandbox
        output: every field is re-checked with the scheduler's own rules
        (the same ones POST /scheduled-tasks applies when the user saves)."""
        if not self.schedule_proposals_available():
            return 1, ("[dra-schedule] 这一轮无人在看（定时任务的运行或 API 调用），不能使用定时任务；"
                       "什么也没有创建。如有需要，在回答里说明建议的任务。")
        # Only a turn the user typed (javis.md §P3.20): a main-line event turn
        # (reminder, task, watch — possibly carrying web content) or a Javis
        # task's run has a broker too, but nobody started it, and a task must
        # not breed tasks. Judged on the host from the turn's own user row
        # (None = typed), like dra-task's connector access.
        from javis import javis_db
        if await javis_db.last_user_source(self.conversation_id) is not None:
            return 1, ("[dra-schedule] 这一轮不是用户亲自发起的（事件、委派的任务或定时运行），"
                       "不能使用 dra-schedule；什么也没有创建。如有需要，用 dra-notify 告诉用户建议的任务，"
                       "等用户在主线里说要，再在那一轮提议。")
        if m.get("action") == "list":
            return 0, await self._list_scheduled_tasks()
        if m.get("action") != "propose":
            return 2, f"dra-schedule: unknown action {m.get('action')!r}"
        raw_tz = m.get("timezone")
        from javis import javis
        in_mainline = await javis.is_mainline_id(self.conversation_id)
        default_mode = "javis" if in_mainline else "new"
        try:
            fields = sched_mod.normalize_task_input({
                "name": m.get("name"), "prompt": m.get("prompt"),
                "conversation_mode": m.get("conversation_mode") or default_mode})
            raw_schedule = m.get("schedule") if isinstance(m.get("schedule"), dict) else None
            schedule = sched_mod.normalize_schedule(raw_schedule)
            tz_name = sched_mod.resolve_timezone(raw_tz if isinstance(raw_tz, str) else None)
            runs = sched_mod.upcoming_runs(schedule, tz_name, sched_mod.utcnow(), 3)
        except sched_mod.ScheduleError as e:
            return 2, f"dra-schedule: {e}. Nothing was proposed; fix the arguments and run it again."
        if not runs:
            return 2, "dra-schedule: 运行时间已过，请选择将来的时间。Nothing was proposed."
        if schedule["type"] == "interval":
            # The grid origin is set when the user saves, not now.
            schedule = {"type": "interval", "hours": schedule["hours"]}
        proposal = {
            "id": uuid.uuid4().hex,
            "name": redact_secrets(fields["name"]),
            "prompt": redact_secrets(fields["prompt"]),
            "schedule": schedule,
            "conversation_mode": fields["conversation_mode"],
        }
        if isinstance(raw_tz, str) and raw_tz.strip():
            proposal["timezone"] = tz_name
        self._pending_schedule = proposal
        tz = ZoneInfo(tz_name)
        when = ", ".join(r.astimezone(tz).strftime("%Y-%m-%d %H:%M") for r in runs)
        if fields["conversation_mode"] == "javis":
            confirm = "用户点卡片上的「检查并创建」、在编辑器里确认后才会创建。"
            where = ("模式 javis：每次到点，任务内容作为 [定时任务「名称」] 事件送进主线，由你在主线处理"
                     "（看得到主线的历史、记忆和工作区；连接器只读；默认不出声，需要时 dra-notify）。"
                     "任务内容就是那时你收到的全部指示，要写清楚到点做什么。")
        else:
            confirm = "用户点卡片上的「检查并创建」、在编辑器里确认（并选择需要的连接器）后才会创建。"
            where = ("注意：任务每次运行都在另一个对话、空的工作区里（continue 模式也只延续任务自己的对话），"
                     "这里写的文件那边都没有——它需要的内容必须写在任务内容里；否则改好任务内容重新提议。")
        return 0, (
            f"[dra-schedule] 已在对话中向用户展示定时任务草稿「{proposal['name']}」。\n"
            f"任务尚未创建：{confirm}"
            "卡片显示在你这条回答的下方。不要说任务已经设置好，也不要把它当作已存在的任务写进记忆；"
            "在回答里简短告诉用户去下方卡片上确认。\n"
            f"{where}\n"
            f"按 {tz_name} 计算的接下来几次运行：{when}"
            f"{'（卡片按用户浏览器的时区显示）' if 'timezone' not in proposal else ''}。"
        )

    async def _list_scheduled_tasks(self) -> str:
        """The conversation owner's tasks, and only theirs: an owner-less
        (API) conversation sees owner-less tasks, never everyone's."""
        conv = await db.get_conversation(self.conversation_id)
        owner = conv.get("user_id") if conv else None
        tasks = await db.list_scheduled_tasks(owner)
        return redact_secrets(sched_mod.tasks_for_agent(tasks, config.scheduled_max_tasks_per_user))

    def _take_schedule_proposal(self) -> Optional[Dict[str, Any]]:
        p, self._pending_schedule = self._pending_schedule, None
        return p

    async def _dispatch_agents(self, m: Dict[str, Any], tool_index: Optional[int] = None) -> str:
        """Answer one `dra-agents` call from this turn's background jobs."""
        action = m.get("action")
        name = str(m.get("name") or "")
        timeout = m.get("timeout") if isinstance(m.get("timeout"), int) else None
        if action == "list":
            return self.bg.list_text()
        if action == "result":
            return self.bg.result_text(name)
        if action == "cancel":
            return await self.bg.cancel(name)
        if action == "send":
            return await self.bg.send(name, str(m.get("message") or ""), timeout,
                                      trace_link=self.traces.link(tool_index))
        if action == "wait":
            names = [str(n) for n in (m.get("names") or []) if isinstance(n, str)]
            # A message from the user ends the wait early: it is delivered
            # right after this tool call, and the agent should react to it
            # rather than sit out a long wait.
            self.steer.changed.clear()
            interrupt = self.steer.changed
            if self.steer.pending():
                interrupt.set()
            return await self.bg.wait(names, bool(m.get("all")), timeout, interrupt)
        return f"[error] unknown dra-agents action {action!r}"

    def _inject_pending(self, segments: Optional[List[dict]] = None) -> List[tuple]:
        """At a round boundary: append what arrived while the agent worked —
        finished background sub-agents, then the user's mid-run messages — as
        ONE user message (one, so no provider sees two user turns in a row).
        Returns the (event, payload) pairs for the stream."""
        jobs = self.bg.take_unreported()
        steers = self.steer.drain()
        if not jobs and not steers:
            return []
        texts, events = [], []
        if jobs:
            texts.append(self.bg.notification(jobs))
            for j in jobs:
                payload = {"name": j.name, "status": j.status, "tool_calls": j.tool_calls,
                           "elapsed": round(j.elapsed(), 1), "work_dir": j.work_dir,
                           "runs": j.runs, "tool_index": j.tool_index()}
                events.append(("bg_agent_notice", payload))
                if segments is not None:
                    segments.append({"type": "notice", "content": json.dumps(payload, ensure_ascii=False),
                                     "startTime": time.time()})
        for it in steers:
            sender = it.get("sender")
            who = {"sender": sender} if sender else {}
            texts.append(steer_message_text(str(it["text"]), sender))
            events.append(("user_steer", {"steer_id": it["id"], "text": it["text"], **who}))
            if segments is not None:
                segments.append({"type": "steer", "content": it["text"],
                                 "steerId": it["id"], "startTime": time.time(), **who})
        text = "\n\n".join(texts)
        last = self.messages[-1] if self.messages else None
        if isinstance(last, dict) and last.get("role") == "user" and isinstance(last.get("content"), str):
            last["content"] = last["content"] + "\n\n" + text
        else:
            self.messages.append({"role": "user", "content": text})
        return events

    async def _await_followups(self, sse=None):
        """The model answered, but background sub-agents still run (or a
        message is queued): wait for the next thing to inject. The streaming
        loop passes its `_sse` and gets the UI events (sub-agent status,
        desktop, questions) yielded meanwhile; the non-streaming loop just
        drains the generator."""
        def ready() -> bool:
            return (self.steer.pending() or not self.bg.has_running()
                    or any(j.status != "running" and not j.reported
                           for j in self.bg.jobs.values()))
        while True:
            # Clear BEFORE checking, so a change landing in between is not lost.
            for ev in (self.bg.changed, self.steer.changed, self.dctx.changed,
                       self.human.changed, self.bg.ui_changed, self.traces.changed):
                ev.clear()
            if sse is not None:
                for ev_name, ev_payload in self._take_interaction_events():
                    yield sse(ev_name, **ev_payload)
            if ready():
                return
            waiters = [asyncio.ensure_future(e.wait()) for e in (
                self.bg.changed, self.steer.changed, self.dctx.changed,
                self.human.changed, self.bg.ui_changed)]
            if sse is not None:  # a sub-agent's step is worth a wakeup only when streamed
                waiters.append(asyncio.ensure_future(self.traces.changed.wait()))
            try:
                await asyncio.wait(waiters, timeout=30,
                                   return_when=asyncio.FIRST_COMPLETED)
            finally:
                for w in waiters:
                    w.cancel()

    def _has_followups(self) -> bool:
        """Should a turn that just produced its answer keep going?"""
        return self.steer.pending() or self.bg.has_running() or any(
            j.status != "running" and not j.reported for j in self.bg.jobs.values())

    async def _dispatch_ask(self, marker: Dict[str, Any],
                            look_notes: Optional[List[str]] = None) -> str:
        """Park the tool call on a `dra-ask` question and return the answer.

        The marker is sandbox output, so every field is re-validated here;
        the broker applies the final caps/redaction. No desktop is created —
        this path must work with computer use disabled.
        """
        if not config.human_ask_enabled:
            return _render_tool_result(
                1, stderr=("[dra-ask 已被配置禁用 (DRA_HUMAN_ASK=0)] "
                           "不要再提问；请基于最合理的假设继续，并在最终回答中说明。"),
                look_notes=look_notes)

        prompt = marker.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return _render_tool_result(
                2, stderr="dra-ask: missing question.",
                look_notes=look_notes)
        options = marker.get("options")
        if options is None:
            options = []
        if not isinstance(options, list) or not all(isinstance(o, str) for o in options):
            return _render_tool_result(
                2, stderr="dra-ask: --options must be a list of strings.",
                look_notes=look_notes)
        default = marker.get("default")
        if default is None:
            default = ""
        if not isinstance(default, str):
            return _render_tool_result(
                2, stderr="dra-ask: --default must be a string.",
                look_notes=look_notes)
        # Normalize exactly as the broker will for the card, so the model is
        # never told to proceed with a default the user was not shown (an
        # untruncated one, or a blank one).
        default = redact_secrets(default.strip())[:config.human_ask_default_max_chars]
        timeout = marker.get("timeout")
        if timeout is not None:
            if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
                return _render_tool_result(
                    2, stderr="dra-ask: --timeout must be a whole number of seconds.",
                    look_notes=look_notes)
            timeout = max(int(config.human_ask_timeout_min),
                          min(int(timeout), int(config.human_ask_timeout_max)))

        to_javis = marker.get("to") == "javis"
        if to_javis and not self.human.ask_javis:
            return _render_tool_result(
                1, stderr=("[这里不能问 Javis] 只有 Javis 派出的任务在它自己的那一轮里可以用 `dra-ask --javis`。"
                           "需要的话用 `dra-ask` 问用户；否则基于最合理的假设继续。"),
                look_notes=look_notes)
        try:
            ans = await self.human.request(
                kind="question", prompt=prompt, options=options,
                timeout=timeout, default=default,
                **({"to": "javis", "javis_wait": config.javis_task_question_wait} if to_javis else {}),
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:  # never let a broker failure kill the tool round
            return _render_tool_result(1, stderr=f"dra-ask: {e}",
                                       look_notes=look_notes)

        text = ask_result_text(ans.status, ans.answer, ans.waited, default, ans.by)
        if to_javis and ans.status == "limit":
            text = ("[问 Javis 的次数已用完] 需要的话用 `dra-ask` 问用户；否则基于最合理的假设继续，并在最终回答中说明。")
        # A timeout with --default is actionable (the agent has a value to
        # proceed with), so it is a success; everything else is advisory.
        ok = ans.status == "answered" or (ans.status == "timeout" and bool(default))
        return _render_tool_result(0 if ok else 1,
                                   stdout=redact_secrets(text),
                                   look_notes=look_notes)

    async def _dispatch_desktop(self, sbx, desktop_markers: List[dict],
                                cu_markers: List[dict],
                                look_notes: Optional[List[str]] = None) -> str:
        """Run the virtual-desktop work a stub asked for, and return the tool
        response that REPLACES the stub's own output.

        The markers are sandbox output, so nothing in them is trusted: each
        action goes through `execute_action`, which re-validates coordinates
        against the real screen size and returns a short detail line. The
        screenshots each action produced ride this tool message (see
        `_tool_message_content`).
        """
        if not config.computer_use_enabled:
            return json.dumps({
                "exit_code": 1, "stdout": "",
                "stderr": "[computer use is disabled by configuration "
                          "(DRA_COMPUTER_USE=0)]",
            }, indent=2, ensure_ascii=False)

        out_blocks: List[str] = []
        err_blocks: List[str] = []
        exit_code = 0

        for marker in desktop_markers:
            code, stdout, stderr = await self._run_desktop_action(marker)
            out_blocks.append(stdout)
            if stderr:
                err_blocks.append(stderr)
            if code:
                exit_code = code

        for marker in cu_markers:
            name = str(marker.get("name") or "desktop_task")
            task = str(marker.get("task") or "")
            if not task:
                err_blocks.append("dra-computer-use: missing task")
                exit_code = 2
                continue
            try:
                res = await run_computer_use_host(
                    self.dctx, sbx, name, task,
                    context=marker.get("context"),
                    overall_timeout=marker.get("timeout"),
                )
            except Exception as e:
                logger.error(f"Computer-use task failed: {e}")
                res = {"result": f"ComputerUse error: {e}", "tool_calls_count": 0,
                       "execution_time": "", "work_dir": "", "exit_code": 1}
            if res.get("token_usage"):
                self._accumulate_usage(res["token_usage"], observe_context=False)
            out_blocks.append(_format_cu_output(res, name, marker.get("output")))
            if res.get("exit_code"):
                exit_code = res["exit_code"]

        stdout = "\n".join(b for b in out_blocks if b)
        # A dra-look in the same command as a desktop call still reports why
        # an image could not be attached (its images are queued either way).
        err_blocks.extend(look_notes or [])
        stderr = "\n".join(err_blocks)
        # Same clipping contract as the normal path (no spill: this is the
        # host's own report of desktop work, not sandbox output).
        stdout = clip_output(stdout, config.tool_stdout_max_length)
        stderr = clip_output(stderr, config.tool_stderr_max_length)
        return json.dumps({
            "exit_code": exit_code, "stdout": stdout, "stderr": stderr,
        }, indent=2, ensure_ascii=False)

    async def _run_desktop_action(self, marker: Dict[str, Any]):
        """One `dra-desktop` action, host-side. Returns (exit_code, stdout,
        stderr); the screenshot (if any) is queued for this tool message."""
        action = marker.get("action")
        if not isinstance(action, str) or not action:
            return 2, "", "dra-desktop: missing action"
        # The desktop must exist (and its stream be up) before an action can
        # run — a non-streaming run still gets a desktop, it just has no live
        # view. Both happen INSIDE the task lock: called concurrently, two
        # `ensure_desktop`s would each see no sandbox and create one, and the
        # loser's sandbox would bill until its timeout with nobody holding it.
        try:
            async with self.dctx.lock:
                await self.dctx.ensure_desktop()
                await self.dctx.start_stream()
                if action == "ask_human":
                    # The stub already refuses an empty instruction; checking
                    # again here matters because the fallback would otherwise
                    # park the turn for the whole hand-off timeout waiting for
                    # a human who was never told what to do.
                    reason = str(marker.get("text") or "").strip()
                    if not reason:
                        return 2, "", "dra-desktop: ask-human needs an instruction"
                    outcome, waited = await self.dctx.request_human(reason)
                    async with self.dctx.input_lock:
                        shot = await self.dctx.screenshot_data_url()
                    self.dctx.consume_takeover()  # covered by the hand-off text
                    if shot:
                        self._pending_desktop_images.append(image_part(shot))
                    text = handoff_result_text(outcome, reason, waited, "zh")
                    return (0 if outcome == "done" else 1), redact_secrets(text), ""
                async with self.dctx.input_lock:
                    r = await self.dctx.execute_action(dict(marker))
                    shot = await self.dctx.screenshot_data_url()
        except Exception as e:
            logger.error(f"Desktop action failed: {e}")
            return 1, "", f"desktop action failed: {e}"
        if shot:
            self._pending_desktop_images.append(image_part(shot))
        # A human may have held the mouse while we waited on the input lock —
        # the model's screen memory is stale, so disclose the interval
        # (one-shot: at most one loop consumes it).
        tk = self.dctx.consume_takeover()
        text = redact_secrets(r["detail"])
        if tk:
            text += "\n" + takeover_note(*tk, "zh")
        if not shot:
            text += "\n[screenshot unavailable — proceed carefully]"
        return (0 if r["ok"] else 1), text, ""

    async def _attach_looked_images(self, sbx, markers: List[dict]) -> List[str]:
        """Turn this round's dra-look markers into pending image parts.

        Returns notes for whatever could NOT be attached; they ride the tool's
        stderr so the model learns why it cannot see a picture instead of
        silently getting nothing. The markers are sandbox output, so
        `attach_image` re-validates every path (containment, type, size).

        Same path twice in one round attaches once: the image is identical.
        Each image enters the rolling vision window, which evicts the oldest
        looks (rewriting their messages in place) to make room — the model is
        told which, so it never refers to an image it can no longer see.
        """
        notes: List[str] = []
        evicted: List[str] = []
        attached: List[dict] = []
        seen = set()
        for marker in markers:
            path = marker.get("path")
            if not isinstance(path, str) or not path or path in seen:
                continue
            seen.add(path)
            part, err = await attach_image(sbx, path, self.ctx.sandbox_envs)
            if err or not part:
                notes.append(f"[dra-look: {err}]")
                continue
            ok, ev = self.vision.admit(part, _look_label(path), self.messages)
            evicted += ev
            if not ok:
                notes.append(f"[dra-look: {path} not attached — too large for the visual "
                             "context; rely on the textual output instead]")
                continue
            self._pending_attach_images.append(part)
            attached.append(part)
        # a multi-look command may have evicted (or superseded) its own images
        self._pending_attach_images = [
            p for p in self._pending_attach_images if self.vision.is_live(p)]
        self._look_previews = await self._store_look_previews(
            [p for p in attached if self.vision.is_live(p)])
        if evicted:
            notes.append(eviction_note(evicted))
        return notes

    def _tool_message_content(self, tool_response: str):
        """Fold the images this tool call produced into its own tool message.

        The image belongs to the `dra-look` result, so that is where it goes:
        one message, correctly aligned with its tool_call, and no synthetic
        user turn injected into the conversation. Verified against the live
        API (2026-09-09): a tool message carrying an image part returns 200,
        adds ~115 prompt tokens over the image-less baseline (so it really
        reaches the encoder) and the model reads the image correctly. Only an
        `assistant`-role image is rejected (hard 400).

        `execute_tool` runs immediately before this, so the pending list only
        ever holds the current call's images. Falls back to the plain JSON
        string when there are none.

        Desktop screenshots ride along in the same content parts, but under a
        ROLLING WINDOW instead of the per-turn budget: a `dra-desktop` action's
        screenshot is stale the moment the next action runs, so keeping the
        newest few and dropping the rest is both cheaper and more accurate
        than spending the turn's vision budget on them.
        """
        # Floored at 1: a window of 0 would mean "attach nothing" here but
        # "prune nothing" in the CU loop — neither matches the knob's name.
        window = max(1, config.computer_use_screenshot_window)
        desktop = self._pending_desktop_images[-window:]
        self._pending_desktop_images = []
        if desktop:
            self._prune_desktop_images(keep=window - len(desktop))
            self._desktop_image_ids.update(id(p) for p in desktop)
        if not self._pending_attach_images and not desktop:
            return tool_response
        content = ([{"type": "text", "text": tool_response}]
                   + self._pending_attach_images + desktop)
        self._pending_attach_images = []
        return content

    def _prune_desktop_images(self, keep: int) -> None:
        """Drop all but the `keep` newest desktop screenshots already in the
        message list (replaced by a text stub, so the history still reads)."""
        seen = 0
        for m in reversed(self.messages):
            # the non-streaming loop keeps provider message objects in the list
            if not isinstance(m, dict):
                continue
            content = m.get("content")
            if m.get("role") != "tool" or not isinstance(content, list):
                continue
            for i in range(len(content) - 1, -1, -1):
                part = content[i]
                if id(part) not in self._desktop_image_ids:
                    continue
                seen += 1
                if seen > keep:
                    self._desktop_image_ids.discard(id(part))
                    content[i] = {"type": "text", "text": "[older desktop screenshot removed]"}

    async def _read_todo_raw(self) -> Optional[str]:
        """Current TODO.md content, or None when unreadable.

        `cat` on a missing file exits non-zero, which e2b raises for — treat
        any failure as "no plan yet" rather than surfacing it.
        """
        try:
            sbx = await self.ctx.ensure_sandbox()
            result = await asyncio.to_thread(sbx.commands.run, "cat TODO.md", timeout=15)
            # This read bypasses execute_bash_async, so scrub here too — and
            # BEFORE truncating, so a credential straddling the cut can't
            # leak a prefix.
            return redact_secrets((result.stdout or "").strip())[:8000]
        except Exception:
            return None

    async def _prime_todo_baseline(self):
        """Record the pre-run TODO.md (init template, or a prior turn's restored
        plan) so only *agent-authored* changes emit plan_update — without this
        the first round surfaced the workspace init template as a "plan"."""
        self._last_todo = await self._read_todo_raw() or ""

    async def _read_todo_if_changed(self) -> Optional[str]:
        """TODO.md content when it changed since the last check, else None."""
        content = await self._read_todo_raw()
        if not content or content == self._last_todo:
            return None
        self._last_todo = content
        self._todo_dirty = True
        return content

    def _take_workspace_update(self) -> Optional[Dict[str, Any]]:
        """The `workspace_update` event's fields for the latest workspace
        scan when it changed since the last emit, else None. Once per round
        (like plan_update) so a 300-file tree isn't re-sent unchanged on every
        tool call. The listing is capped like the stored manifest
        (`newest_files`); the full scan stays in `_workspace_files`."""
        ws = self._workspace_files
        if not ws or ws == self._ws_emitted:
            return None
        self._ws_emitted = ws
        files, truncated = newest_files(ws, config.workspace_list_max_files)
        if not truncated:
            return {"files": files}
        return {"files": files, "files_truncated": True, "files_total": len(ws),
                "files_size": listing_size(ws)}

    def _take_interaction_events(self) -> List[tuple]:
        """UI state changes not yet emitted, as (event, payload).

        Read straight off the turn's DesktopContext and human broker — never
        from a tool result — so the streaming loop can emit them WHILE a GUI
        tool call or a `dra-ask` is still running (see the exec_task race in
        run_stream). Only the streaming run calls this; the non-streaming run
        has no live UI, and the stream URL must not reach its JSON result."""
        out: List[tuple] = []
        url = self.dctx.stream_url
        if url and url != self._interaction_emitted["url"]:
            self._interaction_emitted["url"] = url
            out.append(("desktop_stream", {"url": url}))
        active = self.dctx.takeover_active
        if active != self._interaction_emitted["takeover"]:
            self._interaction_emitted["takeover"] = active
            out.append(("desktop_takeover", {"active": active}))
        # One pending human request at a time (desktop hand-off or dra-ask
        # question). Keyed by request id, so consecutive requests are
        # distinct events. `request_id` (not `id`): the SSE envelope owns id.
        h = self.human.pending
        # (and again when a question to Javis becomes the owner's).
        hid = f"{h['request_id']}:{h['to']}" if h else None
        if hid != self._interaction_emitted["human"]:
            self._interaction_emitted["human"] = hid
            previous_kind = self._interaction_emitted["human_kind"]
            if h:
                out.append(("human_request", {
                    "active": True,
                    "request_id": h["request_id"],
                    "kind": h["kind"],
                    "prompt": h["prompt"],
                    "options": list(h["options"]),
                    "timeout": h["timeout"],
                    "default": h["default"],
                    "started_at": h["started_at"],
                    "to": h["to"],
                }))
                # One-release compatibility alias: a page loaded before this
                # deploy still runs the old JS, which only understands
                # `desktop_handoff`. Remove once old tabs are gone.
                if h["kind"] == "desktop":
                    out.append(("desktop_handoff", {
                        "active": True, "reason": h["prompt"],
                        "timeout": h["timeout"],
                        "started_at": h["started_at"]}))
                elif previous_kind == "desktop":
                    out.append(("desktop_handoff", {"active": False}))
            else:
                out.append(("human_request", {"active": False}))
                if previous_kind == "desktop":
                    out.append(("desktop_handoff", {"active": False}))
            self._interaction_emitted["human_kind"] = h["kind"] if h else None
        for v in self.bg.take_events():
            out.append(("bg_agent", v))
        # Sub-agent steps (foreground ones mid-command, background ones any time).
        for p in self.traces.take_events():
            out.append(("subagent_trace", p))
        return out

    async def _wait_tool_or_interaction_change(self, task: "asyncio.Future") -> None:
        """Block until the tool call finishes or a UI-visible state changes.

        Two wakeup sources: dctx (stream/takeover) and the human broker
        (request created/answered/timed out). They are deliberately separate
        events — Run._changed is a subscriber broadcast, not a wakeup.
        """
        waiters = [
            asyncio.ensure_future(self.dctx.changed.wait()),
            asyncio.ensure_future(self.human.changed.wait()),
            asyncio.ensure_future(self.bg.ui_changed.wait()),
            asyncio.ensure_future(self.traces.changed.wait()),
        ]
        try:
            await asyncio.wait({task, *waiters},
                               return_when=asyncio.FIRST_COMPLETED)
        finally:
            for w in waiters:
                w.cancel()

    def _accumulate_usage(self, usage, *, observe_context: bool = True) -> None:
        """Fold one model round's usage into the turn totals.

        `observe_context=False` for CHILD spend (a sub-agent's `__DRA_USAGE__`
        marker, a computer-use result): those numbers describe the child's own
        context, not this loop's. Feeding them to the meter would move its
        anchor to the child's prompt size (measured: 799,857 → ~52,000), after
        which `needs_compaction()` is False for every later round and this loop
        sails past its real window into a hard 400. The spend still counts.
        """
        fold_usage(self.token_usage, usage)
        if observe_context:
            self.ctx_meter.observe_usage(usage)

    # ── Context-window management ────────────────────────────────────────

    def _context_usage(self) -> Dict[str, Any]:
        """How full this loop's own context is, for the composer's ring: the
        meter's reading, so never a child's spend and never a running total.
        `threshold` is where compaction fires, well short of the window: the
        output reservation counts against the window too."""
        return {
            "tokens": self.ctx_meter.estimate(self.messages),
            "window": context_window(self.model_name),
            "threshold": self.ctx_meter.threshold(),
            "compactions": self.ctx_meter.compactions,
        }

    def _round_max_tokens(self) -> int:
        """Output reservation for the next request, then mark the request
        start for the context meter (call right before the API call)."""
        mt = self.ctx_meter.round_max_tokens(self.messages)
        self.ctx_meter.before_request(self.messages)
        return mt

    @property
    def compactions(self) -> int:
        """How many times this turn's context has been compacted (the counter
        lives on the meter, which the sandbox CLI shares)."""
        return self.ctx_meter.compactions

    async def _maybe_compact(self) -> Optional[Dict[str, Any]]:
        """Compact the message list when the context is nearly full.

        Only the agent's context is compressed — the sandbox and everything in
        it keep running untouched, and a live re-read of them
        (_environment_snapshot) is appended to the summary note."""
        if self.ctx_meter.compactions >= config.context_max_compactions:
            return None
        if not self.ctx_meter.needs_compaction(self.messages):
            return None
        res = await compact_messages(
            self.aclient, self.model_name, self.messages, self._turn_head_len,
            environment=self._environment_snapshot, usage_acc=self.token_usage,
            tail_budget_tokens=self.ctx_meter.tail_budget(),
            chars_per_token=self.ctx_meter.chars_per_token, on_usage=fold_usage,
            archive=self._save_compacted,
        )
        if res is None:
            # Over the threshold but nothing worth folding (everything new is
            # already in the protected tail, or the foldable middle is below
            # min_gain_tokens). Falling through to _record_compaction here
            # would raise TypeError and kill the turn.
            return None
        return await self._record_compaction(res)

    async def _install_turn_records(self) -> None:
        """A follow-up turn: earlier turns' process as searchable files. The
        history only keeps final answers. It is backup, so a failure only
        leaves the directory missing, which the prompt allows for."""
        # More than the system prompt and this turn's question: earlier turns.
        if not self.conversation_id or self._turn_head_len <= 2:
            return
        try:
            rows = await db.get_messages(self.conversation_id)
            records = await asyncio.to_thread(turn_records_mod.conversation_records, rows)
            if not records:
                return
            sbx = await self.ctx.ensure_sandbox()
            await asyncio.gather(*(asyncio.to_thread(sbx.files.write, path, text)
                                   for path, text in records.items()))
        except Exception as e:
            logger.warning(f"Turn records for {self.conversation_id} failed: {e}")

    async def _install_handover(self) -> None:
        """Files the main line handed this task (`dra-task … --file`) that
        wait on this machine (javis_handover.py): into `from_javis/`, then
        gone from here. One that cannot be copied stays for the next turn,
        and the model is told — its message names it."""
        waiting = await asyncio.to_thread(javis_handover.pending, self.conversation_id)
        if not waiting:
            return
        sbx = await self.ctx.ensure_sandbox()
        missing: List[str] = []
        for name, path in waiting:
            try:
                await asyncio.to_thread(_write_local_file_to_sandbox, sbx,
                                        f"{config.sandbox_handover_dir}/{name}", path)
                await asyncio.to_thread(javis_handover.taken, self.conversation_id, path)
            except Exception as e:
                logger.error(f"Handed-over file {name} not installed in {self.conversation_id}: {e}")
                missing.append(name)
        if missing:
            q = self.messages[self._turn_head_len - 1]
            if isinstance(q.get("content"), str):
                q["content"] += "\n\n" + HANDOVER_MISSING_NOTE.format(
                    dir=config.sandbox_handover_dir, names="、".join(missing))

    async def _save_compacted(self, text: str) -> Optional[str]:
        return await save_compacted_record(self.ctx.sbx, text)

    async def _record_compaction(self, res: Dict[str, Any]) -> Dict[str, Any]:
        """Bookkeeping shared by the proactive and the recovery compaction:
        the meter reset, the visual-budget recount, the durable log row and
        the turn's audit trail."""
        self.ctx_meter.compactions += 1
        self.ctx_meter.after_compaction()
        self._recount_images()
        # `compaction_id` links the SSE event / segment to the DB row that
        # holds the note text (the frontend fetches it on demand). None when
        # there is no row — a run without a conversation_id, or a failed
        # insert: losing the log row must never break the turn.
        res["compaction_id"] = None
        if self.conversation_id:
            note = res.get("note") or ""
            try:
                res["compaction_id"] = await db.add_compaction(
                    self.conversation_id, res["mode"], res["rounds"],
                    res["before"], res["after"], note=note, error=res.get("error"),
                    meta={k: res.get(k) for k in (
                        "tail_rounds", "keep_rounds", "tail_budget", "env_chars",
                        "model", "archive") if res.get(k) is not None},
                )
            except Exception as e:
                logger.warning(f"Compaction log row failed ({e}) — continuing without it")
        self.compaction_log.append({k: v for k, v in res.items() if k != "note"})
        return res

    def _recount_images(self) -> None:
        """Images that left the message list no longer cost anything: resync
        the vision window and the desktop-screenshot window with what is
        still there."""
        live = set()
        for m in self.messages:
            content = m.get("content") if isinstance(m, dict) else None
            if isinstance(content, list):
                live.update(id(p) for p in content
                            if isinstance(p, dict) and p.get("type") == "image_url")
        self._desktop_image_ids &= live
        self.vision.resync(self.messages)

    async def _environment_snapshot(self) -> str:
        """Live state of the task's environment for the compaction note —
        re-read from the machines, not remembered."""
        parts: List[str] = []
        todo = await self._read_todo_raw()
        if todo:
            parts.append("**TODO.md（当前内容）**\n```\n" + todo[:4000] + "\n```")
        ws = self._workspace_files
        if ws:
            manifest = ws if isinstance(ws, dict) and "files" in ws else {"files": ws}
            parts.append("**工作区文件**\n" + summarize_workspace(manifest))
        if self.dctx.sbx is not None:
            st = await self.dctx.execute_action({"action": "status"})
            parts.append(
                "**虚拟桌面**：仍在运行，浏览器与登录状态均保留。"
                f"{st.get('detail', '')}。继续桌面操作前先截图确认当前画面。")
        return "\n\n".join(parts)

    def _model_request(self, api_kwargs: dict, stream: bool = False):
        """One attempt at a model round. The SDK's retries are off here: this
        loop retries for itself (model_retry.py), where the wait is visible and
        a stream that breaks midway counts too. Everything else on this client
        (compaction) keeps them."""
        read = config.model_stream_idle_timeout if stream else config.request_timeout
        client = self.aclient.with_options(
            max_retries=0, timeout=httpx.Timeout(read, connect=config.model_connect_timeout))
        return client.chat.completions.create(**api_kwargs)

    def _retry_delay(self, retries: RetryBudget, e: Exception) -> Tuple[Optional[str], Optional[float]]:
        """(reason, seconds to wait) when this failed model call goes again."""
        plan = plan_retry(retries, e)
        if plan is None:
            return None, None
        reason, delay = plan
        logger.warning(f"Model call failed ({reason}), retry {retries.attempt} in {delay:.0f}s: "
                       f"{type(e).__name__}: {e}")
        return reason, delay

    async def _recover_context_overflow(self) -> Tuple[str, Optional[Dict[str, Any]]]:
        """A request was rejected as too long (the meter's projection was off,
        or the provider's window is smaller than configured).
        First response: force a compaction and retry the round. If that is not
        enough: switch to the final no-tools summary round. Then give up.
        Returns ("retry"|"final"|"fail", compaction record or None).

        Unlike the proactive pass this keeps only the newest round verbatim
        and sets no tail budget — the provider just proved the projection was
        optimistic, so at this point every freed token counts. (The summary
        call inside is itself budgeted, and falls back to the deterministic
        trim if it fails, so an overflow cannot make it worse.)
        """
        self._ctx_recovery += 1
        self.ctx_meter.after_compaction()  # the measured anchor clearly lied
        if (self._ctx_recovery == 1
                and self.ctx_meter.compactions < config.context_max_compactions):
            res = await compact_messages(
                self.aclient, self.model_name, self.messages, self._turn_head_len,
                environment=self._environment_snapshot, usage_acc=self.token_usage,
                keep_rounds=1, tail_budget_tokens=None,
                chars_per_token=self.ctx_meter.chars_per_token, on_usage=fold_usage,
                archive=self._save_compacted,
            )
            if res:
                return "retry", await self._record_compaction(res)
            self._ctx_recovery += 1  # nothing left to fold — go straight on
        elif self._ctx_recovery == 1:
            # Compaction is capped (or was already tried this turn): skip the
            # retry but still deliver the no-tools summary round. Falling
            # through to "fail" here costs the user the whole turn's summary
            # AND the turn-end snapshot.
            self._ctx_recovery = 2
        if self._ctx_recovery == 2:
            self.messages.append({
                "role": "user",
                "content": "上下文已接近模型上限，工具已不可用：你现在写的任何内容都无法执行或保存文件。"
                           "只用纯文本回复，不要写工具调用或工具调用标记。请基于已有发现总结并给出最终回答。",
            })
            return "final", None
        return "fail", None

    def _check_tool_limit(self):
        """If max tool calls reached, append a summarization request.

        The caller must then run ONE more model round with tool_choice="none"
        (the "final round") so this message actually reaches the model — the
        old `while search_count < max_tool_calls` loops exited before sending
        it, so users got the last narration instead of a summary.
        """
        if self.search_count >= self.max_tool_calls:
            self.messages.append({
                "role": "user",
                "content": "已达到最大工具调用次数上限，工具已不可用：你现在写的任何内容都无法执行或保存文件。"
                           "只用纯文本回复，不要写工具调用或工具调用标记。请总结你的发现并给出最终回答，说明还有哪些没有完成。"
            })
            logger.warning(f"Reached max tool calls ({self.max_tool_calls})")
            return True
        return False

    async def _finish_deliverables(self, ok: bool) -> None:
        """Turn end, before `complete`: wait for the background uploads and
        put the deliverables' URLs into files_url (only files that still
        exist). The final scan also refreshes the live tree, so the unsaved
        overlay and the last workspace_update see the end state."""
        timeout = (config.eager_upload_flush_timeout if ok
                   else config.eager_upload_flush_timeout_failed)
        t0 = time.time()
        urls, final = await self.ctx.finish_deliverable_uploads(timeout)
        self.files_url.update(urls)
        if final:
            self._workspace_files = self._without_managed_dirs(final)
        waited = time.time() - t0
        if waited > 2:
            logger.info(f"📁 Turn end waited {waited:.1f}s for deliverable uploads")

    def _saves_workspace(self) -> bool:
        """Will this turn snapshot its code workspace at the end? (Never
        with a local workspace or a paused e2b one: see
        _record_local_workspace.)"""
        return bool(self.conversation_id and _cloud_enabled() and self.ctx.sbx is not None
                    and not docker_sandbox.enabled() and not getattr(self.ctx, "persistent", False))

    async def _restore_workspace_backup(self) -> str:
        """A paused e2b workspace that could not be resumed (§P3.27 P3): lay
        its last backup into the new sandbox, if there is one. Returns the
        note for the question."""
        if not (self.conversation_id and _cloud_enabled()):
            return WORKSPACE_LOST_NOTE
        try:
            from core.db import get_conversation
            conv = await get_conversation(self.conversation_id) or {}
        except Exception:
            conv = {}
        key, at = conv.get("workspace_backup_key"), conv.get("workspace_backup_at")
        if key and await self.ctx.restore_snapshot(key):
            logger.info(f"🔄 Workspace of {self.conversation_id} restored from its backup {key}")
            return WORKSPACE_RESTORED_NOTE.format(at=(at or "?")[:16].replace("T", " ") + " UTC")
        return WORKSPACE_LOST_NOTE

    async def _backup_persistent(self) -> None:
        """Turn end of a paused e2b workspace with a bucket configured: back
        it up when it changed and the last backup is old enough (§P3.27 P3).
        Runs after the answer, while the sandbox is alive."""
        if not (getattr(self.ctx, "persistent", False) and self.conversation_id
                and self.ctx.sbx is not None and _cloud_enabled()):
            return
        try:
            from core.db import get_conversation
            conv = await get_conversation(self.conversation_id) or {}
            manifest = self._last_listing
            if not e2b_persist.backup_due(conv, manifest):
                return
            await self.ctx.extend_lifetime(config.snapshot_create_timeout + config.snapshot_upload_total_max + 120)
            await e2b_persist.backup_now(self.conversation_id, self.ctx.sbx, self.ctx.excluded_root_dirs)
        except Exception as e:
            logger.warning(f"Workspace backup of {self.conversation_id} failed: {e}")

    async def _record_local_workspace(self) -> None:
        """Docker backend, turn end: store the workspace directory's listing
        and a `local/…` key — the key rotation is what GCs an imported
        conversation's old OSS snapshots. The next turn's prompt and the
        workspace panel list the directory itself (research._restore_state,
        GET /conversations/{id}), so a turn that is stopped or dies before
        this needs no listing of its own. Instant, so it runs before
        `complete` — and after a failed turn too: the directory is what it
        is, there is no older snapshot a retry could return to."""
        persistent = getattr(self.ctx, "persistent", False)
        if not ((docker_sandbox.enabled() or persistent) and self.conversation_id
                and self.snapshot_cb and self.ctx.sbx is not None):
            return
        # A paused e2b workspace (§P3.27) is recorded the same way: its
        # sandbox's key and listing; the sandbox itself is the workspace.
        key = (self.ctx.persist_key_now() if persistent
               else docker_sandbox.snapshot_key(self.conversation_id))
        if not key:
            return
        manifest = await self.ctx.snapshot_workspace(key)
        if not manifest:
            return
        self._last_listing = manifest
        try:
            await self.snapshot_cb(key, manifest)
        except Exception as e:
            logger.warning(f"Workspace listing not stored: {e}")

    def _unsaved_overlay(self) -> Dict[str, Dict[str, Any]]:
        ws = self._workspace_files or {}
        return {p: {"url": u, "meta": ws.get(p)} for p, u in self.files_url.items() if u}

    async def _mark_workspace_unsaved(self) -> None:
        """Persist "this turn's workspace is not in a snapshot (yet)".

        The streaming path does this BEFORE `complete`: the snapshot then runs
        after the answer, where a restart can kill it — and the next turn must
        not silently restore the older snapshot as if it were current. A
        successful snapshot overwrites this state."""
        if not self.snapshot_cb:
            return
        try:
            await self.snapshot_cb(None, None, overlay=self._unsaved_overlay())
        except Exception as e:
            logger.warning(f"Snapshot state not marked unsaved: {e}")

    async def _finalize_snapshot(self):
        """Snapshot the workspace at the end of a successful turn (must run
        while the sandbox is still alive, i.e. inside `async with self.ctx`).

        Failed turns never reach here, so the previous snapshot stays intact
        for retry. When snapshotting itself fails, the older snapshot stays
        the restore point and this turn's files_url is recorded as an overlay
        (merge_unsaved_manifest): the next turn gets every deliverable at its
        current state, everything else from the older snapshot, and its prompt
        says so. (This used to clear the snapshot state and delete the older
        objects — on 2026-11-07 that threw away a whole workspace over one
        timed-out upload.)
        """
        if not self._saves_workspace():
            return
        # A turn that ran close to sandbox_timeout must not lose the sandbox
        # mid-upload: zip + the whole upload budget + slack.
        await self.ctx.extend_lifetime(
            config.snapshot_create_timeout + config.snapshot_upload_total_max + 120)
        key = f"{config.snapshot_prefix}/{self.conversation_id}/{int(time.time() * 1000)}.zip"
        try:
            manifest = await self.ctx.snapshot_workspace(key)
        except Exception as e:
            logger.warning(f"Snapshot failed: {e}")
            manifest = None
        if not self.snapshot_cb:
            return
        if manifest:
            try:
                await self.snapshot_cb(key, manifest)
            except Exception as e:
                logger.warning(f"Snapshot persist failed: {e}")
        else:
            await self._mark_workspace_unsaved()

    async def _finalize_desktop_snapshot(self):
        """Save the owner's browser profile at the end of a successful turn —
        must run while the desktop is still alive, i.e. inside
        `async with self.ctx, self.dctx`.

        Only a run carrying its owner's profile key saves (javis.md §P3.22,
        §P3.28): attended runs, to the one slot per owner (`local:<owner>` or
        `desktop-profiles/<owner>.zip`). Unattended runs save nothing, and no
        per-conversation desktop snapshot is made any more
        (`desktop_snapshot_cb` is no longer called). No-op when the desktop
        was never created this turn. A failure keeps the previous profile.
        """
        if not (self.conversation_id and self.dctx.sbx is not None):
            return
        try:
            await self.dctx.save_profile(self.desktop_restore_key)
        except Exception as e:
            logger.warning(f"Desktop profile save failed: {e}")

    # ── Non-streaming path ───────────────────────────────────────────────

    async def run_nonstream(self) -> Dict:
        logger.info(f"Processing: {self.user_question[:10000]}...")

        async with self.ctx, self.dctx, self.bridge, self.bg:
            await self.prepare()

            all_thinking = []
            final_round = False  # set when tool budget is exhausted → one last no-tools round
            run_ok = False       # True only when the loop ends with a real final answer
            retries = RetryBudget(config.model_retry_max_wait)

            while True:
                # Only the model call itself is retried: past it, the round's
                # assistant message is in the history, and sending that again
                # without its tool results is a hard 400.
                in_model_call = False
                try:
                    self._inject_pending()
                    await self._maybe_compact()
                    api_kwargs = _build_api_kwargs(
                        self.model_name, self.messages,
                        enable_thinking=self.enable_thinking,
                        reasoning_effort=self.reasoning_effort,
                        max_tokens=self._round_max_tokens(),
                        tool_choice="none" if final_round else None,
                    )
                    in_model_call = True
                    response = await self._model_request(api_kwargs)
                    in_model_call = False
                    retries.reset()
                    self._ctx_recovery = 0
                    usage = getattr(response, "usage", None)
                    self._accumulate_usage(usage)
                    assistant_msg = response.choices[0].message

                    reasoning = _get_reasoning_content(assistant_msg)
                    if reasoning:
                        all_thinking.append(reasoning)

                    self.messages.append(assistant_msg)

                    if assistant_msg.tool_calls and not final_round:
                        # Same grouping as the streaming path: consecutive
                        # execute_bash calls start together, every call is
                        # finished and appended in order.
                        parsed = []
                        for tool_call in assistant_msg.tool_calls:
                            # Malformed argument JSON must not abort the whole
                            # run (the streaming path already tolerates it) —
                            # report it back as a failed tool call instead.
                            try:
                                func_args = json.loads(tool_call.function.arguments)
                            except json.JSONDecodeError:
                                func_args = None
                            if not isinstance(func_args, dict):
                                func_args = None
                            name = tool_call.function.name
                            cmd = (func_args or {}).get("command", "") if name == "execute_bash" else ""
                            parsed.append((tool_call, name,
                                           func_args if func_args is not None
                                           else {"_malformed_arguments": tool_call.function.arguments},
                                           cmd))
                        prestarted: Dict[int, Any] = {}
                        group_end = 0  # calls before this index are already grouped
                        try:
                            for k, (tool_call, func_name, func_args, bash_cmd) in enumerate(parsed):
                                self.search_count += 1
                                # Reaching the first call of a bash run: start
                                # the whole run now — never earlier, so a run
                                # after an edit_file sees that edit done.
                                if (config.parallel_tool_calls and k >= group_end
                                        and _parallel_bash(parsed[k])):
                                    group_end = k + 1
                                    while group_end < len(parsed) and _parallel_bash(parsed[group_end]):
                                        group_end += 1
                                    if group_end - k > 1:
                                        try:
                                            prestarted.update(await self._prestart_bash(
                                                {j: parsed[j][3] for j in range(k, group_end)}))
                                        except Exception as e:
                                            logger.error(f"Parallel tool start failed: {e}")
                                if "_malformed_arguments" in func_args:
                                    tool_response = json.dumps({
                                        "exit_code": -1, "stdout": "",
                                        "stderr": "Tool argument JSON decode failed; command not executed.",
                                    }, ensure_ascii=False)
                                elif func_name not in ("execute_bash", "edit_file"):
                                    tool_response = _unknown_tool_response(func_name)
                                else:
                                    try:
                                        if func_name == "edit_file":
                                            logger.info(f"Tool #{self.search_count}: "
                                                        f"{edit_display_command(func_args).split(chr(10), 1)[0][:800]}")
                                            tool_response = await self.execute_edit(func_args)
                                        else:
                                            logger.info(f"Tool #{self.search_count}: {bash_cmd[:800]}")
                                            tool_response = await (
                                                self.execute_tool(bash_cmd, prestarted[k]) if k in prestarted
                                                else self.execute_tool(bash_cmd))
                                    except Exception as e:
                                        logger.error(f"{func_name} execution error: {e}")
                                        tool_response = json.dumps({
                                            "exit_code": -1, "stdout": "",
                                            "stderr": f"Execution Error: {str(e)}",
                                        }, ensure_ascii=False)

                                self.messages.append({
                                    "role": "tool",
                                    "tool_call_id": tool_call.id,
                                    "content": self._tool_message_content(tool_response),
                                })
                        finally:
                            if prestarted:
                                for f in prestarted.values():
                                    if not f.done():
                                        f.cancel()
                                await asyncio.gather(*prestarted.values(), return_exceptions=True)

                        if self._check_tool_limit():
                            final_round = True  # deliver the summary request in one last round
                    else:
                        if self._has_followups():
                            # background sub-agents still running: wait,
                            # then another round with their results
                            async for _ in self._await_followups():
                                pass
                            continue
                        self.steer.close()
                        run_ok = True
                        break
                except Exception as e:
                    if is_context_length_error(e):
                        action, _rec = await self._recover_context_overflow()
                        logger.warning(f"Context overflow ({action}): {e}")
                        if action == "retry":
                            continue
                        if action == "final":
                            final_round = True
                            continue
                    if in_model_call:
                        _reason, delay = self._retry_delay(retries, e)
                        if delay is not None:
                            await asyncio.sleep(delay)
                            continue
                    logger.error(f"Model call error: {e}")
                    # Recorded on the result (ok/error), NOT appended as an
                    # assistant message: it used to be, and then it was picked
                    # up below as the turn's "answer" and persisted as one.
                    self.run_error = f"Error: {str(e)}"
                    break

            await self._finish_deliverables(run_ok)
            await self._record_local_workspace()
            if run_ok:
                await self._finalize_snapshot()
                await self._backup_persistent()
                await self._finalize_desktop_snapshot()

        processing_time = time.time() - self.start_time
        logger.info(f"Completed in {processing_time:.2f}s with {self.search_count} tool calls")

        final_answer = ""
        for msg in reversed(self.messages):
            m = msg if isinstance(msg, dict) else _message_to_dict(msg)
            if m.get('role') == 'assistant' and m.get('content'):
                final_answer = m['content']
                break
        if not run_ok and not self.run_error:
            self.run_error = "Error: the run ended without a final answer"

        await self._record_skill_usage(run_ok)
        # Blocking file write (full history JSON, can be large) — off the event loop.
        await asyncio.to_thread(
            log_call, self.user_question, final_answer, self.messages,
            self.pics_url, self.files_url, self.prior_files,
        )

        return {
            'question': self.user_question, 'answer': final_answer,
            'referenced_documents': [],
            'pics_url': self.pics_url, 'files_url': self.files_url,
            'first_think': all_thinking[0] if all_thinking else "",
            'history': redact_data_urls(self.messages),
            'think_list': all_thinking,
            'search_count': self.search_count, 'processing_time': processing_time,
            'token_usage': self.token_usage,
            # Compaction records (metadata only — the notes are in `history`
            # and in the context_compactions table).
            'compactions': self.compaction_log,
            'memory_writes': len(self.memory_writes),
            # A failed turn still reports what it produced, but flagged: callers
            # (and persistence) must not mistake an intermediate narration for
            # the answer.
            'ok': run_ok, 'error': None if run_ok else self.run_error,
        }

    # ── Streaming path ───────────────────────────────────────────────────

    async def run_stream(self):
        logger.info(f"Stream processing: {self.user_question[:10000]}...")
        stream_id = str(uuid.uuid4())

        def _sse(etype, **kwargs):
            # `ts` (epoch seconds, server clock) lets a client that replays
            # the run after re-attaching stamp segments with when they really
            # happened — not when the replay reached them — so step timers
            # and durations survive a refresh.
            payload = {"type": etype, "id": stream_id,
                       "datetime": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                       "ts": round(time.time(), 3),
                       **kwargs}
            return f'data: {json.dumps(payload, ensure_ascii=False)}\n\n'

        async with self.ctx, self.dctx, self.bridge, self.bg:
            # The view-only VNC stream exists for the streaming UI's 旁观
            # window; the non-streaming path has no live UI and skips it.
            self.dctx.stream_enabled = True
            # Same for dra-look previews: only the activity feed shows them.
            self._look_previews_enabled = True
            # …and for sub-agent trajectories.
            self.traces.enabled = True
            await self.prepare()

            first_think = ""
            segments: List[dict] = []
            clean_answer_parts: List[str] = []
            final_round = False  # set when tool budget is exhausted → one last no-tools round
            run_ok = False       # True only when the loop ends with a real final answer
            retries = RetryBudget(config.model_retry_max_wait)
            if self.checkpoint is not None:
                async def _store_traces():
                    self.traces.close_all()
                    await self.traces.persist(self.conversation_id)
                    self.traces.annotate(segments)
                self.checkpoint.attach(segments, self.token_usage, _store_traces)

            while True:
                # See run_nonstream: only the model call itself is retried.
                in_model_call = False
                if self.checkpoint is not None:
                    await self.checkpoint.tick()
                try:
                    # What arrived while the agent worked: finished background
                    # sub-agents and the user's mid-run messages.
                    for ev_name, ev_payload in self._inject_pending(segments):
                        yield _sse(ev_name, **ev_payload)
                    compaction = await self._maybe_compact()
                    if compaction:
                        # The brain was compressed, the world was not — tell
                        # the user, and keep it in the persisted activity feed.
                        # The NOTE rides the live event only (the divider
                        # expands without a round trip); the persisted segment
                        # keeps the stats + `compaction_id` — a 2-3k-token
                        # note per compaction would otherwise ride every
                        # conversation load, and the text is one fetch away.
                        yield _sse("context_compacted", **compaction)
                        yield _sse("context_usage", **self._context_usage())
                        stored = {k: v for k, v in compaction.items() if k != "note"}
                        segments.append({
                            "type": "compaction", "content": json.dumps(stored),
                            "startTime": time.time(),
                        })
                    api_kwargs = _build_api_kwargs(
                        self.model_name, self.messages,
                        enable_thinking=self.enable_thinking,
                        reasoning_effort=self.reasoning_effort,
                        stream=True,
                        max_tokens=self._round_max_tokens(),
                        tool_choice="none" if final_round else None,
                    )
                    # What a retry takes back on the client: this round's deltas
                    # are already on screen, though not yet in `segments`.
                    yield _sse("round_begin")
                    in_model_call = True
                    response = await self._model_request(api_kwargs, stream=True)
                    self._ctx_recovery = 0
                    round_usage = None

                    current_reasoning = ""
                    current_content = ""
                    think_start = 0.0
                    answer_start = 0.0
                    tool_calls_buffer: Dict[int, Dict] = {}
                    stream_tool_counter = 0
                    finish_reason = None

                    async for chunk in response:
                        # Background sub-agents keep working during a model
                        # round: their steps should not wait for it to end.
                        if self.traces.has_pending():
                            for p in self.traces.take_events():
                                yield _sse("subagent_trace", **p)
                        # With stream_options.include_usage the provider appends
                        # a final usage-only chunk (empty choices) — capture it
                        # before the choice guard skips it.
                        chunk_usage = getattr(chunk, "usage", None)
                        self._accumulate_usage(chunk_usage)
                        if chunk_usage is not None:
                            round_usage = chunk_usage
                        choice = chunk.choices[0] if chunk.choices else None
                        if not choice:
                            continue

                        delta = choice.delta
                        finish_reason = choice.finish_reason or finish_reason

                        reasoning_delta = ""
                        if hasattr(delta, 'reasoning_content') and delta.reasoning_content:
                            reasoning_delta = delta.reasoning_content
                            if not current_reasoning and not think_start:
                                think_start = time.time()
                            current_reasoning += reasoning_delta
                            if not first_think:
                                first_think += reasoning_delta

                        content_delta = delta.content or ""
                        if content_delta:
                            if not current_content and not answer_start:
                                answer_start = time.time()
                            current_content += content_delta

                        if delta.tool_calls:
                            for tc_delta in delta.tool_calls:
                                idx = tc_delta.index
                                if idx not in tool_calls_buffer:
                                    stream_tool_counter += 1
                                    tool_calls_buffer[idx] = {
                                        "id": "", "name": "", "arguments": "",
                                        "_pending_idx": self.search_count + stream_tool_counter,
                                        "_start_time": time.time(),
                                        "_extracted_prev": "",
                                        "_desc_sent": False,
                                    }
                                if tc_delta.id:
                                    tool_calls_buffer[idx]["id"] = tc_delta.id
                                if tc_delta.function:
                                    if tc_delta.function.name:
                                        tool_calls_buffer[idx]["name"] = tc_delta.function.name
                                    if tc_delta.function.arguments:
                                        tool_calls_buffer[idx]["arguments"] += tc_delta.function.arguments
                                        # Extract clean command from partial JSON
                                        func_name = tool_calls_buffer[idx].get("name", "")
                                        if func_name in ("execute_bash", "edit_file"):
                                            partial = tool_calls_buffer[idx]["arguments"]
                                            full_extracted = (
                                                _extract_command_from_partial(partial)
                                                if func_name == "execute_bash"
                                                else edit_display_command(_partial_edit_args(partial)))
                                            prev = tool_calls_buffer[idx].get("_extracted_prev", "")
                                            # Deltas append on the client, so only a
                                            # strict extension can be sent; anything
                                            # else (an edit field streamed out of
                                            # schema order) waits for the final
                                            # tool_call event, which replaces it.
                                            if (len(full_extracted) > len(prev)
                                                    and full_extracted.startswith(prev)):
                                                new_chars = full_extracted[len(prev):]
                                                tool_calls_buffer[idx]["_extracted_prev"] = full_extracted
                                                yield _sse("tool_call_delta",
                                                           index=tool_calls_buffer[idx]["_pending_idx"],
                                                           content=new_chars)
                                            # The step's label, once complete — before
                                            # the command when the model writes it
                                            # first (Qwen), after it otherwise
                                            # (DeepSeek); the UI takes either.
                                            if (func_name == "execute_bash"
                                                    and not tool_calls_buffer[idx]["_desc_sent"]):
                                                desc = tool_description(
                                                    _extract_complete_string(partial, "description"))
                                                if desc:
                                                    tool_calls_buffer[idx]["_desc_sent"] = True
                                                    yield _sse("tool_call_desc",
                                                               index=tool_calls_buffer[idx]["_pending_idx"],
                                                               description=desc)
                                        else:
                                            # Unknown function — fall back to raw JSON
                                            yield _sse("tool_call_delta",
                                                       index=tool_calls_buffer[idx]["_pending_idx"],
                                                       content=tc_delta.function.arguments)

                        if reasoning_delta:
                            yield _sse("thinking", content=reasoning_delta)
                        if content_delta:
                            yield _sse("text", content=content_delta)

                    if finish_reason is None:
                        raise StreamCutOff("the stream ended without a finish_reason")
                    in_model_call = False
                    retries.reset()

                    if round_usage is not None:
                        yield _sse("context_usage", **self._context_usage())

                    # Append structured segments for this round
                    if current_reasoning:
                        segments.append({
                            "type": "think", "content": current_reasoning,
                            "startTime": think_start or time.time(),
                        })
                    if current_content:
                        segments.append({
                            "type": "answer", "content": current_content,
                            "startTime": answer_start or time.time(),
                        })
                        clean_answer_parts.append(current_content)

                    # Handle tool calls or final answer
                    if (finish_reason == "tool_calls" or tool_calls_buffer) and not final_round:
                        assistant_msg_dict = {
                            "role": "assistant",
                            "content": current_content if current_content else "",
                            "reasoning_content": current_reasoning if current_reasoning else "",
                            "tool_calls": [
                                {
                                    "id": tc["id"],
                                    "type": "function",
                                    "function": {
                                        "name": tc["name"],
                                        "arguments": tc["arguments"],
                                    }
                                }
                                for tc in [tool_calls_buffer[i] for i in sorted(tool_calls_buffer.keys())]
                            ],
                        }
                        self.messages.append(assistant_msg_dict)

                        # Parse every call of the round first. A run of consecutive
                        # execute_bash calls is one GROUP: their sandbox halves start
                        # together (`_prestart_bash`), then each is finished, reported
                        # and appended in order exactly as a lone call would be.
                        # edit_file (and anything malformed) is a barrier: it runs alone,
                        # after everything before it has finished.
                        calls = []
                        for idx in sorted(tool_calls_buffer.keys()):
                            tc = tool_calls_buffer[idx]
                            func_name = tc["name"]
                            try:
                                func_args = json.loads(tc["arguments"])
                            except json.JSONDecodeError:
                                func_args = {"_malformed_arguments": tc["arguments"]}
                            if not isinstance(func_args, dict):
                                func_args = {"_malformed_arguments": tc["arguments"]}
                            if func_name == "execute_bash":
                                bash_cmd = func_args.get("command", "")
                            elif func_name == "edit_file" and "_malformed_arguments" not in func_args:
                                bash_cmd = edit_display_command(func_args)
                            elif func_name != "edit_file":
                                bash_cmd = unknown_call_display(func_name, func_args)
                            else:
                                bash_cmd = str(func_args)
                            tc["_description"] = (tool_description(func_args.get("description"))
                                                  if func_name == "execute_bash" else "")
                            calls.append((tc, func_name, func_args, bash_cmd))

                        pos = 0
                        while pos < len(calls):
                            end = pos + 1
                            if config.parallel_tool_calls and _parallel_bash(calls[pos]):
                                while end < len(calls) and _parallel_bash(calls[end]):
                                    end += 1
                            group = calls[pos:end]
                            pos = end

                            indices = []
                            # A parallel group is labelled on each of its calls
                            # (first index + size) so the feed can bracket them
                            # — live and after a reload. Lone calls carry nothing.
                            par_ev, par_seg = {}, {}
                            if len(group) > 1:
                                first = self.search_count + 1
                                par_ev = {"parallel_group": first, "parallel_size": len(group)}
                                par_seg = {"parallelGroup": first, "parallelSize": len(group)}
                            for tc, func_name, func_args, bash_cmd in group:
                                self.search_count += 1
                                indices.append(self.search_count)
                                cmd_preview = bash_cmd[:20000] + "..." if len(bash_cmd) > 20000 else bash_cmd
                                desc_ev = {"description": tc["_description"]} if tc["_description"] else {}
                                yield _sse("tool_call", index=self.search_count, command=cmd_preview,
                                           **desc_ev, **par_ev)
                                segments.append({
                                    "type": "tool_call", "content": cmd_preview,
                                    "startTime": tc.get("_start_time", time.time()),
                                    "toolIndex": self.search_count,
                                    "command": cmd_preview,
                                    **desc_ev,
                                    **par_seg,
                                })

                            # Before a command that may run for an hour.
                            if self.checkpoint is not None:
                                await self.checkpoint.tick()
                            prestarted: Dict[int, Any] = {}
                            batch_start = time.time()
                            if len(group) > 1:
                                try:
                                    prestarted = await self._prestart_bash(
                                        {k: c[3] for k, c in enumerate(group)},
                                        {k: indices[k] for k in range(len(group))})
                                except Exception as e:
                                    # e.g. the sandbox could not be created: run them
                                    # one by one, each reports its own error.
                                    logger.error(f"Parallel tool start failed: {e}")
                                    prestarted = {}
                            try:
                                for k, (tc, func_name, func_args, bash_cmd) in enumerate(group):
                                    tool_index = indices[k]
                                    malformed_args = "_malformed_arguments" in func_args
                                    if malformed_args:
                                        tool_response = json.dumps({
                                            "exit_code": -1, "stdout": "",
                                            "stderr": "Tool argument JSON decode failed; command not executed.",
                                        }, ensure_ascii=False)
                                        exec_time = 0.0
                                    elif func_name == "execute_bash":
                                        logger.info(f"Stream tool #{tool_index}: {bash_cmd[:800]}")
                                        exec_start = batch_start if prestarted else time.time()
                                        try:
                                            # The tool runs as a task so desktop state
                                            # changes reach the UI MID-call: a GUI task
                                            # runs for minutes, and the 旁观 window /
                                            # takeover are useless if the stream URL
                                            # only arrives after it returned.
                                            exec_task = asyncio.ensure_future(
                                                self.execute_tool(bash_cmd, prestarted[k], tool_index)
                                                if k in prestarted
                                                else self.execute_tool(bash_cmd, tool_index=tool_index))
                                            try:
                                                while True:
                                                    # clear BEFORE reading: a change
                                                    # landing while we yield re-sets it.
                                                    self.dctx.changed.clear()
                                                    self.human.changed.clear()
                                                    self.bg.ui_changed.clear()
                                                    self.traces.changed.clear()
                                                    for ev_name, ev_payload in self._take_interaction_events():
                                                        yield _sse(ev_name, **ev_payload)
                                                    if exec_task.done():
                                                        break
                                                    await self._wait_tool_or_interaction_change(exec_task)
                                            finally:
                                                if not exec_task.done():
                                                    # run cancelled / stream closed:
                                                    # unwind the tool before the
                                                    # sandboxes are torn down.
                                                    exec_task.cancel()
                                                    await asyncio.gather(
                                                        exec_task, return_exceptions=True)
                                            tool_response = exec_task.result()
                                        except Exception as e:
                                            logger.error(f"Bash error: {e}")
                                            tool_response = json.dumps({
                                                "exit_code": -1, "stdout": "",
                                                "stderr": f"Execution Error: {str(e)}",
                                            }, ensure_ascii=False)
                                        exec_time = time.time() - exec_start
                                    elif func_name == "edit_file":
                                        logger.info(f"Stream tool #{tool_index}: {bash_cmd.split(chr(10), 1)[0][:800]}")
                                        exec_start = time.time()
                                        try:
                                            tool_response = await self.execute_edit(func_args)
                                        except Exception as e:
                                            logger.error(f"edit_file error: {e}")
                                            tool_response = json.dumps({
                                                "exit_code": -1, "stdout": "",
                                                "stderr": f"Execution Error: {str(e)}",
                                            }, ensure_ascii=False)
                                        exec_time = time.time() - exec_start
                                    else:
                                        tool_response = _unknown_tool_response(func_name)
                                        exec_time = 0.0

                                    try:
                                        resp_exit_code = json.loads(tool_response).get("exit_code", -1)
                                    except Exception:
                                        resp_exit_code = -1

                                    mem_write = self._take_memory_write()
                                    mem_extra = {"memory": mem_write} if mem_write else {}
                                    # UI-only, like `memory`: the model's tool message
                                    # (appended below) never carries these URLs.
                                    looked = self._take_look_previews()
                                    if looked:
                                        mem_extra["images"] = looked
                                    proposal = self._take_schedule_proposal()
                                    yield _sse("tool_resp", index=tool_index,
                                              response=tool_response, exit_code=resp_exit_code,
                                              exec_time=exec_time, **mem_extra,
                                              **({"schedule_proposal": proposal} if proposal else {}))
                                    segments.append({
                                        "type": "tool_resp", "content": tool_response,
                                        "startTime": time.time(), "toolIndex": tool_index,
                                        "responseText": tool_response, "exitCode": resp_exit_code,
                                        "execTime": exec_time, **mem_extra,
                                        **({"scheduleProposal": proposal} if proposal else {}),
                                    })

                                    self.messages.append({
                                        "role": "tool",
                                        "tool_call_id": tc["id"],
                                        "content": self._tool_message_content(tool_response),
                                    })
                            finally:
                                # Cancelled / failed mid-group: no sibling may keep
                                # running after the sandboxes are torn down.
                                if prestarted:
                                    for f in prestarted.values():
                                        if not f.done():
                                            f.cancel()
                                    await asyncio.gather(*prestarted.values(), return_exceptions=True)

                        # Surface the agent's TODO.md as a live plan update —
                        # the frontend renders it as a progress card. Once per
                        # round (not per tool call) to keep the overhead to a
                        # single `cat` between model rounds.
                        todo = await self._read_todo_if_changed()
                        if todo is not None:
                            yield _sse("plan_update", content=todo)

                        # Live workspace tree for the frontend panel — the
                        # per-round scan already produced this for free.
                        ws = self._take_workspace_update()
                        if ws is not None:
                            yield _sse("workspace_update", **ws)

                        # Desktop state that changed outside a tool call
                        # (e.g. a takeover released during a model round).
                        for ev_name, ev_payload in self._take_interaction_events():
                            yield _sse(ev_name, **ev_payload)

                        if self._check_tool_limit():
                            final_round = True  # deliver the summary request in one last round

                        continue
                    else:
                        # Final answer — no tool calls
                        self.messages.append({
                            "role": "assistant",
                            "content": current_content if current_content else "",
                            "reasoning_content": current_reasoning if current_reasoning else "",
                        })
                        if self._has_followups():
                            # Background sub-agents still running, or the user
                            # wrote mid-run: this was not the end. Wait for the
                            # next of them (streaming the UI meanwhile), and
                            # go another round with it.
                            async for ev in self._await_followups(_sse):
                                yield ev
                            continue
                        # No await between the check above and this close:
                        # nothing can slip into the queue unseen.
                        self.steer.close()
                        run_ok = True
                        break

                except Exception as e:
                    if is_context_length_error(e):
                        action, rec = await self._recover_context_overflow()
                        logger.warning(f"Context overflow ({action}): {e}")
                        if rec:
                            # A recovery compaction is as user-visible as a
                            # proactive one — same event, same divider.
                            yield _sse("context_compacted", **rec)
                            yield _sse("context_usage", **self._context_usage())
                            stored = {k: v for k, v in rec.items() if k != "note"}
                            segments.append({
                                "type": "compaction", "content": json.dumps(stored),
                                "startTime": time.time(),
                            })
                        if action == "retry":
                            continue
                        if action == "final":
                            final_round = True
                            continue
                    if in_model_call:
                        reason, delay = self._retry_delay(retries, e)
                        if delay is not None:
                            # The attempt's reasoning is thrown away with the rest.
                            if not any(s["type"] == "think" for s in segments):
                                first_think = ""
                            yield _sse("model_retry", attempt=retries.attempt, delay=delay, reason=reason)
                            await asyncio.sleep(delay)
                            continue
                    logger.error(f"Stream error: {e}")
                    error_msg = f"\n\n⚠️ Error: {str(e)}"
                    left = self.steer.close()
                    if left:
                        yield _sse("steer_unapplied",
                                   items=[{"steer_id": i["id"], "text": i["text"]} for i in left])
                    yield _sse("error", message=error_msg)
                    self.run_error = error_msg
                    break

            # ── Turn end. The answer goes out BEFORE the workspace snapshot:
            # with the snapshot first, the result cards (they render on
            # `complete`) waited for the sandbox→OSS upload — 10 min on
            # 2026-11-07 for an upload that then failed anyway.
            await self._finish_deliverables(run_ok)
            await self._record_local_workspace()
            ws = self._take_workspace_update()
            if ws is not None:
                yield _sse("workspace_update", **ws)
            saving = run_ok and self._saves_workspace()
            if saving:
                # Persisted first, so a snapshot that never completes (failure,
                # restart) still leaves the next turn a correct, flagged state.
                await self._mark_workspace_unsaved()

            processing_time = time.time() - self.start_time

            # Only the last round's content is the final answer (matches old stripMarkers behavior).
            # Intermediate narrations are preserved in segments for rendering, but excluded
            # from the answer field to keep history compact across multi-turn conversations.
            clean_answer = clean_answer_parts[-1] if clean_answer_parts else ""

            # Persist the final plan as a single segment: it rides the complete
            # event into the messages table, so the plan card survives a refresh.
            # The frontend reads the last plan segment and never renders it inline.
            # Only when the agent actually wrote to TODO.md — after baseline
            # priming, _last_todo alone would just be the init template.
            if self._todo_dirty and self._last_todo:
                segments.append({
                    "type": "plan", "content": self._last_todo,
                    "startTime": time.time(),
                })

            # Sub-agent trajectories: whatever never reported its end is over
            # now; the last steps go out live, the whole of each is stored (the
            # panel fetches it after a reload) and its tool_call segment says
            # where — with a summary, so the feed row needs no fetch.
            self.traces.close_all()
            for p in self.traces.take_events():
                yield _sse("subagent_trace", **p)
            await self.traces.persist(self.conversation_id)
            self.traces.annotate(segments)

            # `ok`/`error`: a failed turn still sends `complete` (its segments, files
            # and token spend are real), but `answer` is then only the last
            # intermediate narration — persistence stores the row flagged with
            # `error` instead of passing it off as the answer.
            if not run_ok and not self.run_error:
                self.run_error = "\n\n⚠️ Error: the run ended without a final answer"
            extra = {"history": redact_data_urls(self.messages)} if self.include_history else {}
            await self._record_skill_usage(run_ok)
            yield _sse("complete", think=first_think, answer=clean_answer,
                       segments=segments, **extra,
                       pics_url=self.pics_url, files_url=self.files_url,
                       referenced_documents=[], search_count=self.search_count,
                       processing_time=processing_time,
                       token_usage=self.token_usage,
                       # Metadata only — the notes ride the live context_compacted
                       # events and the context_compactions table.
                       compactions=self.compaction_log,
                       memory_writes=len(self.memory_writes),
                       # The snapshot still runs: files outside outputs/ are
                       # served from it, so the workspace panel says so.
                       workspace_saving=saving,
                       ok=run_ok, error=None if run_ok else self.run_error)
            # [DONE] closes the run (Run.closed): a follow-up may start now.
            # It waits for the rest of this generator first
            # (workspace_saves, held by _stream_with_persistence).
            yield 'data: [DONE]\n\n'

            if run_ok:
                t_tail = time.time()
                await self._finalize_snapshot()
                await self._backup_persistent()
                await self._finalize_desktop_snapshot()
                logger.info(f"Post-answer workspace save took {time.time() - t_tail:.1f}s")

        logger.info(f"Stream completed in {processing_time:.2f}s with {self.search_count} tool calls"
                    f" (sandbox closed at {time.time() - self.start_time:.1f}s)")

        # Blocking file write (full history JSON, can be large) — off the event loop.
        await asyncio.to_thread(
            log_call, self.user_question, clean_answer, self.messages,
            self.pics_url, self.files_url, self.prior_files,
        )


# ============================================================================
# Module-level entry points (backwards-compatible signatures)
# ============================================================================

async def _usage_scope(conversation_id: Optional[str], usage_owner: Optional[str]) -> Optional[Dict]:
    """Whose ledger a turn's tokens go to, or None to record nothing: a
    conversation that doesn't exist, or a call with no known caller."""
    try:
        if conversation_id:
            return await db.usage_context(conversation_id)
    except Exception as e:
        logger.warning(f"Usage lookup failed for {conversation_id}: {e}")
        return None
    if usage_owner:
        return {"user_id": None if usage_owner == "api" else usage_owner, "task_id": None, "source": "typed"}
    return None


def _held(ctx) -> float:
    """A sandbox context's held seconds; 0 for anything else (test doubles)."""
    try:
        value = ctx.held_seconds_now()
    except Exception:
        return 0.0
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


async def _record_usage(scope: Optional[Dict], loop: "AgentLoop", conversation_id: Optional[str]) -> None:
    """Runs in the entry points' `finally`, so a failed or stopped turn is
    counted too: `complete` never arrives for a cancelled run, and its tokens
    were still spent. Never raises into the turn."""
    if not scope:
        return
    # Billed time counts even for a turn that spent no tokens (javis.md §P3.29).
    ctx, dctx = getattr(loop, "ctx", None), getattr(loop, "dctx", None)
    sandbox_s, desktop_s = _held(ctx), _held(dctx)
    backend = getattr(ctx, "held_backend", None)
    backend = backend if isinstance(backend, str) else None
    if not loop.token_usage.get("total_tokens") and not sandbox_s and not desktop_s:
        return
    try:
        await db.record_usage_event(scope["user_id"], conversation_id, scope["task_id"],
                                    loop.model_name, loop.token_usage, source=scope.get("source"),
                                    sandbox_seconds=sandbox_s,
                                    sandbox_backend=backend,
                                    desktop_seconds=desktop_s)
    except Exception as e:
        logger.warning(f"Failed to record usage for {conversation_id}: {e}")


async def stream_qa(
    user_question: str, history: List,
    model_name: str = config.model_name,
    max_tool_calls: int = config.max_tool_calls,
    file_name: Optional[List[str]] = None,
    prior_files: Optional[Dict[str, str]] = None,
    conversation_id: Optional[str] = None,
    restore_snapshot_key: Optional[str] = None,
    snapshot_cb=None,
    desktop_restore_key: Optional[str] = None,
    desktop_snapshot_cb=None,
    restore_overlay: Optional[Dict[str, str]] = None,
    include_history: bool = True,
    project_bundle: Optional[str] = None,
    memory: Optional["memory_mod.MemoryContext"] = None,
    skills: Optional["skills_mod.SkillsContext"] = None,
    mcp: Optional["mcp_mod.McpContext"] = None,
    reasoning_effort: Optional[str] = None,
    usage_owner: Optional[str] = None,
    turn_context: Optional[str] = None,
    checkpoint=None,
):
    # Resolve the Run BEFORE building the loop: its human broker must be the
    # loop's broker from the first round, and the answer endpoint reads
    # Run.human directly (it must not race the loop attachment). Detached
    # runs only — a connection-bound stream has no registry entry and gets
    # the disabled default (a question returns `unavailable`, never parks).
    run = run_registry.get_run(conversation_id) if conversation_id else None
    usage_scope = await _usage_scope(conversation_id, usage_owner)
    loop = AgentLoop(
        user_question=user_question, history=history,
        model_name=model_name, max_tool_calls=max_tool_calls,
        file_name=file_name, prior_files=prior_files,
        conversation_id=conversation_id,
        restore_snapshot_key=restore_snapshot_key,
        restore_overlay=restore_overlay,
        snapshot_cb=snapshot_cb,
        desktop_restore_key=desktop_restore_key,
        desktop_snapshot_cb=desktop_snapshot_cb,
        include_history=include_history,
        human_broker=run.human if run is not None else None,
        steer_queue=run.steer if run is not None else None,
        project_bundle=project_bundle,
        memory=memory,
        skills=skills,
        mcp=mcp,
        reasoning_effort=reasoning_effort,
        turn_context=turn_context,
    )
    loop.checkpoint = checkpoint
    # Expose the live loop (and its turn-scoped desktop context) to the
    # /desktop/takeover endpoint.
    if run is not None:
        run.agent_loop = loop
    try:
        async for event in loop.run_stream():
            yield event
    finally:
        await _record_usage(usage_scope, loop, conversation_id)
        # A finished run stays in the registry for FINISHED_TTL; don't pin
        # the loop (full message list incl. base64 images) for that long.
        if run is not None and run.agent_loop is loop:
            run.agent_loop = None


async def non_stream_qa(
    user_question: str, history: List,
    model_name: str = config.model_name,
    max_tool_calls: int = config.max_tool_calls,
    file_name: Optional[List[str]] = None,
    prior_files: Optional[Dict[str, str]] = None,
    conversation_id: Optional[str] = None,
    restore_snapshot_key: Optional[str] = None,
    snapshot_cb=None,
    desktop_restore_key: Optional[str] = None,
    desktop_snapshot_cb=None,
    restore_overlay: Optional[Dict[str, str]] = None,
    project_bundle: Optional[str] = None,
    memory: Optional["memory_mod.MemoryContext"] = None,
    skills: Optional["skills_mod.SkillsContext"] = None,
    mcp: Optional["mcp_mod.McpContext"] = None,
    reasoning_effort: Optional[str] = None,
    usage_owner: Optional[str] = None,
    turn_context: Optional[str] = None,
) -> Dict:
    loop = AgentLoop(
        user_question=user_question, history=history,
        model_name=model_name, max_tool_calls=max_tool_calls,
        file_name=file_name, prior_files=prior_files,
        conversation_id=conversation_id,
        restore_snapshot_key=restore_snapshot_key,
        restore_overlay=restore_overlay,
        snapshot_cb=snapshot_cb,
        desktop_restore_key=desktop_restore_key,
        desktop_snapshot_cb=desktop_snapshot_cb,
        project_bundle=project_bundle,
        memory=memory,
        skills=skills,
        mcp=mcp,
        reasoning_effort=reasoning_effort,
        turn_context=turn_context,
    )
    usage_scope = await _usage_scope(conversation_id, usage_owner)
    try:
        return await loop.run_nonstream()
    finally:
        await _record_usage(usage_scope, loop, conversation_id)
