"""
DeepResearchAgent — context compaction: compress the agent's BRAIN, never its WORLD.

A long turn (deep research, and especially GUI work, where every look / click
/ scroll is a tool round) grows the message list until it no longer fits the
model. DeepSeek counts the output reservation inside the window too, so a
prompt that leaves no room for `max_tokens` fails the round outright — and
with it the whole turn.

Compaction rewrites ONLY the message list:

    [system] [prior turns] [this turn's question]  ← head: kept verbatim
    [round 1] … [round N-k]                        ← middle: → one summary note
    [round N-k+1] … [round N]                      ← tail: kept verbatim

The task's STATE SPACE is never touched — the code sandbox's files and the
desktop sandbox with its logged-in browser keep running exactly as they are.
The summary is the agent's notebook, not its memory of the world: after
compacting, the caller appends a live re-read of the environment (TODO.md,
workspace tree, desktop window) so ground truth comes from the machines, not
from what the summary remembers about them.

A summary is lossy, so what it replaces is not thrown away: the caller's
`archive` saves the full record of the folded rounds as a file in the sandbox,
and the note names it, so the agent can look a detail up instead of redoing
the work. Costs no tokens unless it is read, and leaves the prompt prefix alone.

When the summary call itself fails, a deterministic fallback trims old tool
outputs and drops old images instead, so the turn still continues.
"""

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple


@dataclass
class CompactionSettings:
    """Knobs, injected by the caller.

    Deliberately NOT read from `config` at import time: this module is shared
    verbatim with the in-sandbox sub-agent CLI (which has no config module and
    no way to import one), so it stays dependency-free and the host wires the
    real values in through `configure()`. The defaults mirror AgentConfig, so
    a caller that forgets to configure still behaves sanely.
    """
    context_window_tokens: Dict[str, int] = field(default_factory=dict)
    context_window_default: int = 131_072
    ratio: float = 0.80                    # compact past this share of (window - max_tokens)
    keep_recent_rounds: int = 4            # at most this many newest rounds stay verbatim…
    tail_budget_ratio: float = 0.25        # …and only while they fit this share of the threshold
    min_gain_tokens: int = 6_000           # skip when the foldable part is smaller than this
    summary_max_tokens: int = 6_000
    max_compactions: int = 8               # per turn (main loop and each sub-agent)
    # Per model, the `extra_body` that switches its thinking OFF for the
    # summary call. Summarizing is extraction, not reasoning: thinking doubles
    # the latency of a call that is already tight on budget. The host derives
    # it from config.thinking_kwargs (each provider spells it differently); a
    # model not listed is called without one and just keeps thinking.
    thinking_off_extra_body: Dict[str, Dict[str, Any]] = field(default_factory=dict)


SETTINGS = CompactionSettings()
logger = logging.getLogger("context_compaction")


def _identity(text: str) -> str:
    return text


_redact: Callable[[str], str] = _identity


def configure(settings: Optional[CompactionSettings] = None,
              log: Optional[logging.Logger] = None,
              redact: Optional[Callable[[str], str]] = None) -> None:
    """Wire this module up. The host calls it from config.py with the real
    knobs and the global secret redactor; the sandbox CLI calls it with its
    own env-derived values (and leaves `redact` at the identity — the sub-agent
    only ever compacts its OWN transcript, which the host redacts on the way
    out)."""
    global SETTINGS, logger, _redact
    if settings is not None:
        SETTINGS = settings
    if log is not None:
        logger = log
    if redact is not None:
        _redact = redact


# Rough token estimate for messages added since the last measured request.
# Chinese is ~1 token per 1-1.5 chars and JSON/English ~4 chars per token —
# 2 chars/token errs on the side of compacting a little early.
_CHARS_PER_TOKEN = 2.0
_IMAGE_TOKENS = 1500   # a 1024x720 screenshot is ~1k tokens; err high

COMPACT_SYSTEM_PROMPT = """You compress the working memory of an autonomous research agent so it can keep working after its context window filled up. You receive the transcript of its work so far in this task (its thoughts, tool commands and tool outputs). Write the notes the agent will continue from — it will NOT see the transcript again.

Write in the language of the user's task. Use exactly these sections:

## 任务与约束
The user's request and every requirement, constraint and preference stated so far (keep wording that matters).

## 已完成的工作
What was done, in order, one line each — commands/tools that mattered and their outcome.

## 关键发现
Every fact, number, quote and conclusion gathered so far that the final answer may need — EACH with its exact source URL or file path. Do not drop findings to save space; drop narration instead.

## 文件
Every file written or edited in the workspace (exact path) and what it contains.

## 桌面与浏览器
If a virtual desktop was used: which sites/pages are open, where the user is logged in, what was being done there. Omit if unused.

## 失败与弯路
What did not work and why — so it is not retried.

## 下一步
The concrete next actions to finish the task.

Rules: copy URLs, file paths, names and numbers EXACTLY; never invent facts; do not restate tool documentation or the system prompt; be dense — target under 2,500 words."""

COMPACTION_NOTE = """[上下文压缩] 本轮对话太长，为了继续工作，你之前的 {rounds} 轮工具调用已被压缩为下面的笔记（原始记录已移出上下文）。
{archive}
**环境没有被压缩，也没有任何改变**：沙箱里的所有文件、虚拟桌面和浏览器（含登录状态）都原样保留。笔记只是你的记忆；涉及文件或页面的具体内容时，以环境里的实时状态为准——需要细节就重新读取文件、截图，而不是凭笔记猜测。

{summary}

---
### 环境实时状态（压缩时刚刚读取）
{environment}

请从「下一步」继续完成任务，不要重复已经完成的工作。"""

ARCHIVE_NOTE = """
**压缩前的完整记录保存在 `{path}`**（未经摘要的命令和输出，可能很大）。笔记里缺细节时，先用 `grep -n` / `sed -n` 在这个文件里查，不要整份读取，也不要重新运行已经做过的命令。
"""

ARCHIVE_HEADER = """# 上下文压缩前的完整记录（{rounds} 轮工具调用）
图片不在此文件中。若开头是一篇 [上下文压缩] 笔记，那是更早一次压缩的结果，其中写着更早记录的路径。

"""


def _f(m: Any, key: str) -> Any:
    """Field of a message — a dict, or an SDK message object (the
    non-streaming loop appends the provider's message objects as-is)."""
    if isinstance(m, dict):
        return m.get(key)
    v = getattr(m, key, None)
    if key == "tool_calls" and v:
        return [{"function": {"arguments": getattr(getattr(tc, "function", None), "arguments", "") or ""}}
                for tc in v]
    return v if isinstance(v, (str, list)) or v is None else None


def context_window(model: str) -> int:
    return SETTINGS.context_window_tokens.get(model, SETTINGS.context_window_default)


def usable_input_tokens(model: str, max_tokens: int) -> int:
    """Largest prompt the API accepts with this output reservation."""
    return context_window(model) - max_tokens


def _content_text_and_images(content: Any) -> Tuple[str, int]:
    if isinstance(content, str):
        return content, 0
    text, images = [], 0
    if isinstance(content, list):
        for p in content:
            if not isinstance(p, dict):
                continue
            if p.get("type") == "text":
                text.append(p.get("text") or "")
            elif p.get("type") == "image_url":
                images += 1
    return "\n".join(text), images


def _measure(messages: List[dict]) -> Tuple[int, int]:
    """(text chars, image count) of a message list."""
    chars, images = 0, 0
    for m in messages:
        t, n = _content_text_and_images(_f(m, "content"))
        chars += len(t) + len(_f(m, "reasoning_content") or "")
        images += n
        for tc in _f(m, "tool_calls") or []:
            fn = tc.get("function") if isinstance(tc, dict) else None
            chars += len((fn or {}).get("arguments") or "")
    return chars, images


def estimate_tokens(messages: List[dict], chars_per_token: float = _CHARS_PER_TOKEN) -> int:
    chars, images = _measure(messages)
    return int(chars / chars_per_token) + images * _IMAGE_TOKENS


def find_rounds(messages: List[dict], start: int) -> List[int]:
    """Indices (>= start) where a round begins: an assistant message. A round
    is the assistant message plus the tool results that answer it, so cutting
    only at these indices never orphans a tool message from its call."""
    return [i for i in range(start, len(messages)) if _f(messages[i], "role") == "assistant"]


def plan_split(messages: List[dict], head_len: int, keep_rounds: int,
               tail_budget_tokens: Optional[int] = None,
               chars_per_token: float = _CHARS_PER_TOKEN) -> Optional[Tuple[int, int]]:
    """(middle_start, tail_start) or None when there is nothing to compact.

    The verbatim tail is chosen by WEIGHT, not just count: the newest rounds
    are kept while they fit `tail_budget_tokens` (and at most `keep_rounds`),
    but always at least the newest one. Keeping "the last 4 rounds" alone
    failed exactly where it matters — the bulk (a 50k-char search dump, a
    36k-char page) sat in the newest rounds, so each compaction only folded
    away the oldest tiny round and freed nothing (measured: 35.2k → 36.0k).
    The middle may begin with an earlier compaction note — re-summarizing it
    folds old notes into the new one instead of stacking them."""
    rounds = find_rounds(messages, head_len)
    if len(rounds) < 2:
        return None
    bounds = rounds + [len(messages)]
    kept, used = 0, 0
    for k in range(len(rounds) - 1, 0, -1):   # never keep round 0 → middle non-empty
        size = estimate_tokens(messages[bounds[k]:bounds[k + 1]], chars_per_token)
        if kept >= keep_rounds:
            break
        if kept and tail_budget_tokens is not None and used + size > tail_budget_tokens:
            break
        kept += 1
        used += size
    tail_start = rounds[len(rounds) - max(1, kept)]
    if tail_start <= head_len:
        return None
    return head_len, tail_start


def _render_message(m: dict, out_cap: int) -> str:
    role = _f(m, "role")
    text, images = _content_text_and_images(_f(m, "content"))
    img = f" [+{images} image(s) not shown]" if images else ""
    if role == "assistant":
        parts = []
        if _f(m, "reasoning_content"):
            r = _f(m, "reasoning_content")
            parts.append("(thinking) " + (r if len(r) <= out_cap else r[:out_cap] + " …"))
        if text:
            parts.append(text)
        for tc in _f(m, "tool_calls") or []:
            fn = (tc.get("function") or {}) if isinstance(tc, dict) else {}
            args = fn.get("arguments") or ""
            try:
                data = json.loads(args)
            except Exception:
                data = None
            if isinstance(data, dict) and isinstance(data.get("command"), str):
                cmd = data["command"]
            elif isinstance(data, dict) and "action" in data:
                # an edit_file call (the main agent's, or a sub-agent's — both have the tool)
                cmd = f"edit_file {data.get('action', '')} {data.get('path', '')}"
                for key in ("old_str", "new_str", "file_text"):
                    if isinstance(data.get(key), str):
                        cmd += f"\n[{key}]\n{data[key]}"
            else:
                cmd = args
            if len(cmd) > out_cap:
                cmd = cmd[:out_cap] + " …[command truncated]"
            parts.append(f"$ {cmd}")
        return "### AGENT\n" + "\n".join(parts)
    if role == "tool":
        if len(text) > out_cap:
            half = out_cap // 2
            text = text[:half] + f"\n…[{len(text) - out_cap} chars omitted]…\n" + text[-half:]
        return "### TOOL OUTPUT" + img + "\n" + text
    label = "USER" if role == "user" else str(role).upper()
    return f"### {label}{img}\n{text}"


def render_transcript(messages: List[dict], budget_chars: int) -> str:
    """Transcript of the middle for the summarizer, squeezed under the budget
    by tightening the per-output cap (the summary call must fit the window
    too)."""
    cap = 8000
    while True:
        out = "\n\n".join(_render_message(m, cap) for m in messages)
        if len(out) <= budget_chars or cap <= 300:
            return out[:budget_chars]
        cap //= 2


def unfold_tool_json(text: str) -> str:
    """A tool message is usually a JSON object, so a multi-line stdout is ONE
    line with escaped newlines. In a file that defeats grep: a hit returns the
    whole output (measured: 103K chars back into the context). Print each
    field as plain text instead."""
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return text
    if not isinstance(data, dict):
        return text
    parts = []
    for key, value in data.items():
        if value in ("", None):
            continue
        if isinstance(value, str):
            parts.append(f"[{key}]\n{value}" if "\n" in value else f"[{key}] {value}")
        else:
            parts.append(f"[{key}] {json.dumps(value, ensure_ascii=False)}")
    return "\n".join(parts)


def render_archive(messages: List[dict], rounds: int) -> str:
    """The folded rounds in full, for the sandbox file: no per-output cap,
    unlike render_transcript, whose budget exists for the summary call."""
    rendered = []
    for m in messages:
        block = _render_message(m, 10 ** 12)
        if _f(m, "role") == "tool":
            head, _, body = block.partition("\n")
            block = head + "\n" + unfold_tool_json(body)
        rendered.append(block)
    return ARCHIVE_HEADER.format(rounds=rounds) + "\n\n".join(rendered)


TRUNCATED_TAG = "...[truncated]"


def clip_output(text: str, limit: int, spill_path: Optional[str] = None,
                tail_ratio: float = 1 / 3) -> str:
    """Fit one tool-output stream into `limit` chars, keeping its HEAD and its
    TAIL.

    Shared by every loop that feeds command output back to a model (main
    agent, host sub-agents, the in-sandbox sub-agent CLI, computer use). The
    old cut kept only the head, and the end of an output is exactly where the
    error, the traceback, the summary line or the final count sits. The middle
    is dropped instead, at line boundaries when one is close. `spill_path`,
    when the caller saved the whole stream to a file, is named in the note so
    the model can read the omitted part on demand (sed -n / grep / tail).

    The note's chars come on top of `limit` — it is short, and its wording is
    what tells the model the output is incomplete.
    """
    if limit <= 0 or len(text) <= limit:
        return text
    tail_n = max(0, min(limit, int(limit * tail_ratio)))
    head_n = limit - tail_n
    head = text[:head_n]
    nl = head.rfind("\n")
    if nl >= head_n * 0.8:
        head = head[:nl + 1]
    tail = text[len(text) - tail_n:] if tail_n else ""
    nl = tail.find("\n")
    if 0 <= nl <= tail_n * 0.2:
        tail = tail[nl + 1:]
    omitted = len(text) - len(head) - len(tail)
    note = (f"{TRUNCATED_TAG} {omitted:,} of {len(text):,} chars omitted from the "
            f"middle (showing the first {len(head):,} and the last {len(tail):,}).")
    if spill_path:
        note += (f" The full output is saved in {spill_path} — read the part you "
                 "need from that file (sed -n / grep / tail) instead of re-running "
                 "the command.")
    return head + ("" if head.endswith("\n") else "\n") + f"\n{note}\n\n" + tail


def microcompact(messages: List[dict], start: int, end: int, keep_chars: int = 600,
                 archive_path: Optional[str] = None) -> None:
    """Deterministic fallback (no model call): shrink every tool output in
    [start, end) to its head and tail and drop its images. There is no note
    here to name the archive, so each shrunk output names it itself."""
    where = f"; full record: {archive_path}" if archive_path else ""
    for i in range(start, min(end, len(messages))):
        m = messages[i]
        if not isinstance(m, dict) or m.get("role") != "tool":
            continue
        text, images = _content_text_and_images(m.get("content"))
        if len(text) > keep_chars:
            half = keep_chars // 2
            text = text[:half] + f"\n…[trimmed {len(text) - keep_chars} chars to save context{where}]…\n" + text[-half:]
        if images:
            text += f"\n[{images} older image(s) removed to save context{where}]"
        m["content"] = text


async def summarize(client, model: str, middle: List[dict], usage_acc: Optional[dict] = None,
                    on_usage: Optional[Callable[[dict, Any], None]] = None) -> str:
    """One model call that turns the middle of the transcript into notes.

    `on_usage(acc, usage)` folds the call's own token spend into the caller's
    accumulator — the summary call is real spend and must show up in the
    turn's stats. Passed in rather than imported: the host folds into its
    `fold_usage`, the sandbox CLI into its own copy of the same shape.
    """
    max_out = SETTINGS.summary_max_tokens
    budget_tokens = int(usable_input_tokens(model, max_out) * 0.7)
    transcript = render_transcript(middle, int(budget_tokens * _CHARS_PER_TOKEN))
    kwargs: Dict[str, Any] = {}
    if model in SETTINGS.thinking_off_extra_body:
        # Summarizing is extraction, not reasoning — thinking off keeps it fast
        # and keeps the reasoning tokens out of a call that is already tight.
        kwargs["extra_body"] = SETTINGS.thinking_off_extra_body[model]
    response = await client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": COMPACT_SYSTEM_PROMPT},
            {"role": "user", "content": "以下是需要压缩的工作记录：\n\n" + transcript
                                        + "\n\n请按要求输出压缩笔记。"},
        ],
        max_tokens=max_out,
        **kwargs,
    )
    if usage_acc is not None and on_usage is not None:
        on_usage(usage_acc, getattr(response, "usage", None))
    summary = (response.choices[0].message.content or "").strip()
    if len(summary) < 200:
        raise ValueError(f"summary too short ({len(summary)} chars)")
    return summary


async def compact_messages(client, model: str, messages: List[dict], head_len: int,
                           environment: Optional[Callable] = None,
                           usage_acc: Optional[dict] = None,
                           keep_rounds: Optional[int] = None,
                           tail_budget_tokens: Optional[int] = None,
                           chars_per_token: float = _CHARS_PER_TOKEN,
                           on_usage: Optional[Callable[[dict, Any], None]] = None,
                           archive: Optional[Callable] = None
                           ) -> Optional[Dict[str, Any]]:
    """Compact `messages` IN PLACE (the list object is kept — callers may hold
    references). Returns the compaction record or None when there was nothing
    to compact. `environment` is an async callable returning a live state
    report appended to the note — the world, re-read, not remembered.
    `archive` is an async callable that saves the folded rounds' full record
    and returns its path (None when the write failed); it is backup, so a
    failure only drops the path from the note.

    The returned record is the audit trail of one compaction, and every field
    is there for a reason:

        mode         'summary' (a note was produced) or 'trim' (deterministic
                     fallback — the summary call failed)
        note         the EXACT text the model continued from: the compaction
                     note, including the live environment re-read. Empty for
                     'trim'. Callers persist/serve it; it is what the user is
                     shown when they ask "compressed into WHAT?"
        error        why the model call failed ('trim' only) — without it a
                     fallback is a silent quality drop
        archive      where the folded rounds' full record was saved, or None
        rounds       how many tool rounds were folded away
        tail_rounds  how many newest rounds stayed verbatim
        before/after token estimates, for tuning the thresholds
        env_chars, model, keep_rounds, tail_budget — knob provenance: which
                     settings produced this result.
    """
    if keep_rounds is None:
        keep_rounds = SETTINGS.keep_recent_rounds
    split = plan_split(messages, head_len, keep_rounds, tail_budget_tokens, chars_per_token)
    if split is None:
        return None
    mid_start, tail_start = split
    middle = messages[mid_start:tail_start]
    # Not worth a model call: the note itself costs ~2-3k tokens, so folding
    # a few small rounds frees nothing (or grows the list — measured).
    if estimate_tokens(middle, chars_per_token) < SETTINGS.min_gain_tokens:
        return None
    n_rounds = len(find_rounds(middle, 0))
    tail_rounds = len(find_rounds(messages, tail_start))
    before = estimate_tokens(messages, chars_per_token)
    base = {"rounds": n_rounds, "tail_rounds": tail_rounds, "before": before,
            "model": model, "keep_rounds": keep_rounds,
            "tail_budget": tail_budget_tokens, "note_chars": 0, "env_chars": 0}
    archive_path = None
    if archive is not None:
        try:
            # Same redaction chokepoint as the note: this text leaves the loop.
            archive_path = await archive(_redact(render_archive(middle, n_rounds)))
        except Exception as e:
            logger.warning(f"Saving the compacted record failed: {e}")
    base["archive"] = archive_path
    try:
        summary = await summarize(client, model, middle, usage_acc, on_usage)
    except Exception as e:
        logger.warning(f"Context compaction summary failed ({e}) — trimming old tool outputs instead")
        microcompact(messages, mid_start, tail_start, archive_path=archive_path)
        after = estimate_tokens(messages, chars_per_token)
        return {**base, "mode": "trim", "note": "", "error": f"{type(e).__name__}: {e}",
                "after": after}
    env = ""
    if environment is not None:
        try:
            env = await environment()
        except Exception as e:
            logger.warning(f"Compaction environment snapshot failed: {e}")
    note = COMPACTION_NOTE.format(rounds=n_rounds, summary=summary,
                                  archive=ARCHIVE_NOTE.format(path=archive_path) if archive_path else "",
                                  environment=env or "（无可用的实时状态）")
    # Defense in depth: the note is built from tool outputs that already went
    # through the redactor, and the environment re-read is redacted too, so
    # this is normally a no-op. It runs anyway because this text is persisted
    # and served back to the user — the same rule as every other chokepoint.
    note = _redact(note)
    messages[mid_start:tail_start] = [{"role": "user", "content": note}]
    after = estimate_tokens(messages, chars_per_token)
    logger.info(f"🧠 Context compacted: {n_rounds} rounds → note "
                f"({len(note)} chars); ~{before} → ~{after} tokens")
    return {**base, "mode": "summary", "note": note, "error": None,
            "note_chars": len(note), "env_chars": len(env), "after": after}


class ContextMeter:
    """Tracks how full the context is: the API's measured prompt_tokens
    for the last request plus an estimate of what was appended since.

    The chars-per-token ratio is LEARNED from those measurements (text chars
    of the request ÷ its measured text tokens): a fixed 2.0 overestimated
    English-heavy research context and triggered compaction too early."""

    def __init__(self, model: str, max_tokens: int):
        self.model = model
        self.max_tokens = max_tokens
        self.last_prompt_tokens = 0
        self.last_req_len = 0
        self.chars_per_token = _CHARS_PER_TOKEN
        self._req_chars = 0
        self._req_images = 0
        # How many compactions this turn has already run. Lives here so the
        # host loop and the sandbox CLI share one implementation of the cap.
        self.compactions = 0

    def before_request(self, messages: List[dict]) -> None:
        self.last_req_len = len(messages)
        self.last_prompt_tokens = 0
        self._req_chars, self._req_images = _measure(messages)

    def observe_usage(self, usage: Any) -> None:
        if usage is None:
            return
        pt = usage.get("prompt_tokens") if isinstance(usage, dict) else getattr(usage, "prompt_tokens", None)
        if isinstance(pt, int) and pt > 0:
            self.last_prompt_tokens = pt
            text_tokens = pt - self._req_images * _IMAGE_TOKENS
            if self._req_chars > 2000 and text_tokens > 500:
                self.chars_per_token = max(1.2, min(5.0, self._req_chars / text_tokens))

    def estimate(self, messages: List[dict]) -> int:
        if self.last_prompt_tokens and self.last_req_len <= len(messages):
            return self.last_prompt_tokens + estimate_tokens(
                messages[self.last_req_len:], self.chars_per_token)
        return estimate_tokens(messages, self.chars_per_token)

    def threshold(self) -> int:
        return int(usable_input_tokens(self.model, self.max_tokens) * SETTINGS.ratio)

    def tail_budget(self) -> int:
        """How much of the newest context may stay verbatim after compacting."""
        return int(self.threshold() * SETTINGS.tail_budget_ratio)

    def needs_compaction(self, messages: List[dict]) -> bool:
        return self.estimate(messages) >= self.threshold()

    def round_max_tokens(self, messages: List[dict]) -> int:
        """Output reservation for the next request, shrunk near the edge so
        prompt + max_tokens never exceeds the window."""
        room = context_window(self.model) - self.estimate(messages) - 2048
        return max(4096, min(self.max_tokens, room))

    def after_compaction(self) -> None:
        # The measured number described the pre-compaction list.
        self.last_prompt_tokens = 0
