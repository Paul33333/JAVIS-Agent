"""
Host side of the sandbox → host marker protocol, and tool-result shaping.

Sandbox tools (dra-subagent, dra-look, dra-desktop / dra-computer-use, dra-ask)
report to the host with single-line `__DRA_*__ {json}` markers on stderr. This
module extracts them, gates the forgeable ones on the command actually
invoking the tool (`_command_invokes_tool`), checks that a `dra-ask` is a
standalone command, renders the `{exit_code, stdout, stderr}` tool result, and
folds provider / sub-agent token usage (`fold_usage`). Pure functions only —
`AgentLoop` (agent_loop.py) and the computer-use loop are the callers.
"""

import json
import re
from typing import Any, Dict, List, Optional

from core.config import config, redact_secrets
from shared.context_compaction import clip_output

# Out-of-band channel from the sandbox back to whoever launched the command.
# Both markers are single stderr lines carrying one JSON object; the caller
# folds them in and strips them before the model sees the tool response.
#
#   __DRA_USAGE__ {...}  sub-agent token spend — sub-agents run *inside the
#                        sandbox* and call the model API themselves, so their
#                        usage never passes through this process.
#   __DRA_LOOK__  {...}  a `dra-look` result: the resolved path of an image to
#                        read and attach. The command itself is a real sandbox
#                        process, so it composes with the shell like any other
#                        tool; only the delivery needs this channel.
#
# Cosmetic-only trust boundary: a user-driven `echo` of a marker can inflate
# the reported numbers or name an image the agent could have looked at anyway
# (attach_image still enforces containment, type and size).
USAGE_MARKER = "__DRA_USAGE__"
LOOK_MARKER = "__DRA_LOOK__"
#   __DRA_DESKTOP__ {...}  one virtual-desktop action (dra-desktop)
#   __DRA_CU__      {...}  a computer-use task (dra-computer-use)
#
# These two are a different kind of marker from the ones above: usage and look
# markers are *consumed* (the command did the work; the marker only carries a
# by-product), while these are *dispatched* — the sandbox stub validated the
# arguments and the BACKEND then does the actual work, because the desktop is
# a second e2b sandbox only this process can reach. Their tool response is
# therefore REPLACED by the desktop result, not appended to.
DESKTOP_MARKER = "__DRA_DESKTOP__"
CU_MARKER = "__DRA_CU__"
#   __DRA_ASK__ {...}  a `dra-ask` question: the stub only parsed it; the
#                      backend parks the tool call until the user answers.
ASK_MARKER = "__DRA_ASK__"
#   __DRA_BG_AGENT__ {...}  `dra-subagent NAME --task … --background`: the CLI
#                           only validated the arguments; the backend starts
#                           the sub-agent as a background job of this turn.
#   __DRA_AGENTS__   {...}  `dra-agents list|wait|result|cancel|send`: the
#                           backend owns the background jobs, so it answers.
# Both are dispatched like the desktop / ask markers (output REPLACED).
BG_AGENT_MARKER = "__DRA_BG_AGENT__"
AGENTS_MARKER = "__DRA_AGENTS__"
#   __DRA_JAVIS__ {...}  `dra-notify` / `dra-later` / `dra-watch` / `dra-task`
#                        (Javis main line): the backend stores the notice /
#                        sets the follow-up / runs the watch / starts the task.
JAVIS_MARKER = "__DRA_JAVIS__"
JAVIS_TOOLS = {"notify": "dra-notify", "later": "dra-later", "watch": "dra-watch", "task": "dra-task"}
#   __DRA_SCHEDULE__ {...}  `dra-schedule propose …`: a scheduled-task proposal.
#                           The backend re-validates it and puts a 定时任务草稿
#                           card in the chat (the user creates the task, never
#                           the agent); its output is REPLACED by the outcome.
SCHEDULE_MARKER = "__DRA_SCHEDULE__"
# (`__DRA_KEY_REJECTED__` is handled inside execute_bash_async — see
# sandbox_secrets.handle_key_markers.)


def _marker_re(marker: str) -> "re.Pattern":
    return re.compile(rf"^{re.escape(marker)} (\{{.*\}})[ \t]*$", re.MULTILINE)


_MARKER_RES = {m: _marker_re(m) for m in
               (USAGE_MARKER, LOOK_MARKER, DESKTOP_MARKER, CU_MARKER,
                ASK_MARKER, BG_AGENT_MARKER, AGENTS_MARKER, JAVIS_MARKER, SCHEDULE_MARKER)}


def extract_markers(text: str, marker: str):
    """Split one kind of marker out of a stdout/stderr blob.

    Returns (cleaned_text, [payload dicts]) preserving emission order. Several
    markers can appear at once — `dra-look a.png & dra-look b.png & wait`, or a
    loop over a glob, merges them into one stream.
    """
    if not text or marker not in text:
        return text, []
    rx = _MARKER_RES.get(marker) or _marker_re(marker)
    found = []
    for m in rx.finditer(text):
        try:
            payload = json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            found.append(payload)
    if not found:
        return text, []
    return rx.sub("", text).strip("\n"), found


def extract_usage_markers(text: str):
    return extract_markers(text, USAGE_MARKER)


def extract_look_markers(text: str):
    return extract_markers(text, LOOK_MARKER)


def _format_cu_output(res: Dict[str, Any], name: str, output: Optional[str]) -> str:
    """Render a computer-use result exactly like the in-sandbox CLI renders a
    sub-agent's, so the main agent sees one shape whichever tool it used."""
    if output == "json":
        return json.dumps({k: v for k, v in res.items() if k != "token_usage"},
                          indent=2, ensure_ascii=False)
    lines = [f"=== Computer Use: {name} ==="]
    if res.get("execution_time"):
        lines.append(f"Time: {res['execution_time']}")
    if res.get("tool_calls_count"):
        lines.append(f"Tool calls count: {res['tool_calls_count']}")
    if res.get("work_dir"):
        lines.append(f"Work directory: {res['work_dir']}")
    lines.append("---")
    lines.append(res.get("result", "No result returned."))
    return "\n".join(lines)


# A tool name in COMMAND POSITION: start of the command, or right after a
# shell separator. Deliberately not a bare `in` — the same lesson as the
# frontend's classifyCommand, and here it also bounds what a forged marker can
# do (see _command_invokes_tool). The name must END there too (`dra-desktop-
# notes.md` is a file, not the tool).
# Split into prefix/suffix and assembled with concatenation, NOT str.format:
# the character classes contain literal `{`/`}`, which format() would parse
# as a replacement field.
_TOOL_POS_PREFIX = r"(?:^|[\n;|&(`{])\s*(?:(?:do|then|else|elif)\s+)?"
_TOOL_POS_SUFFIX = r"(?=\s|$|[;&|)`}])"
# Heredoc body (`cat > f << 'EOF' … EOF`): an arbitrary document, so a line in
# it that starts with `dra-desktop` sits at a "command position" without ever
# running. Kept: the opener line (a pipe after `<<EOF` does run). A body with
# no closing delimiter runs to the end. `<<<` (here-string) is not a heredoc.
_HEREDOC_RE = re.compile(
    r"(?<!<)<<(?!<)-?[ \t]*(['\"]?)([A-Za-z_]\w*)\1([^\n]*)\n[\s\S]*?(?:^[ \t]*\2[ \t]*$|\Z)",
    re.M)
# Quoted strings are data too: `grep -E "x|dra-desktop" page.html` would
# otherwise put the tool name right after a `|`.
_QUOTED_RE = re.compile(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"")


def _command_invokes_tool(command: str, tool: str) -> bool:
    """Does `command` actually RUN `tool`? Heredoc bodies and quoted strings
    are stripped first — both are data the agent may have copied from a
    page, and either one used to satisfy this gate for a command that only
    MENTIONS the tool (the gate is what keeps a forged marker in that same
    command's output from driving the desktop)."""
    cmd = _HEREDOC_RE.sub(lambda m: "<<" + m.group(2) + m.group(3), command)
    cmd = _QUOTED_RE.sub("''", cmd)
    return re.search(_TOOL_POS_PREFIX + re.escape(tool) + _TOOL_POS_SUFFIX,
                     cmd) is not None


def extract_desktop_markers(text: str):
    return extract_markers(text, DESKTOP_MARKER)


def extract_cu_markers(text: str):
    return extract_markers(text, CU_MARKER)


def extract_ask_markers(text: str):
    return extract_markers(text, ASK_MARKER)


# Anything that turns one shell command into a compound one. The ask stub
# returns before the backend parks the tool call, so a chained follow-up would
# run before any answer exists — the question is rejected instead.
_ASK_FORBIDDEN_RE = re.compile(r"[;&|<>()`{}\n]")
_ASK_CONTROL_RE = re.compile(
    r"^\s*(?:if|then|elif|else|fi|for|while|until|do|done|case|esac|select|function)\b")
# A `#` at the start of a word begins a shell comment (quoted strings are
# already masked by the caller).
_ASK_COMMENT_RE = re.compile(r"(?:^|\s)#[^\n]*")
def _tool_word_re(tool: str) -> "re.Pattern":
    return re.compile(rf"(?<![\w./-]){re.escape(tool)}(?![\w-])")
_LINE_CONTINUATION_RE = re.compile(r"(?<!\\)((?:\\\\)*)\\\r?\n")


def ask_command_is_standalone(command: str):
    """(ok, reason). Is `command` one lone `dra-ask …` invocation?"""
    return command_is_standalone(command, "dra-ask")


def extract_bg_agent_markers(text: str):
    return extract_markers(text, BG_AGENT_MARKER)


def extract_agents_markers(text: str):
    return extract_markers(text, AGENTS_MARKER)


def extract_javis_markers(text: str):
    return extract_markers(text, JAVIS_MARKER)


def extract_schedule_markers(text: str):
    return extract_markers(text, SCHEDULE_MARKER)


# `cd DIR && ` in front of a tool: prints nothing (a failing cd stops the
# line before the tool), so the output is still the stub's alone.
_CD_PREFIX_RE = re.compile(r"^cd\s+[^\s;&|<>()`{}]+\s*&&\s*")


def command_is_standalone(command: str, tool: str, allow_cd: bool = False):
    """(ok, reason). Is `command` one lone `<tool> …` invocation?

    `allow_cd` also accepts one leading `cd DIR && ` (dra-schedule: models
    write it out of habit — DeepSeek did on both live runs).

    The marker transport is post-hoc: the sandbox stub exits before the host
    waits, so `dra-ask … && next` would run `next` before any answer exists.
    This rejects every compound shape. Quoted strings and heredoc bodies are
    masked first, so a question/option containing `;`, `|` or `&&` is fine.
    """
    cmd = command.strip()
    cmd = _HEREDOC_RE.sub(lambda m: "<<" + m.group(2) + m.group(3), cmd)
    cmd = _QUOTED_RE.sub("''", cmd)
    # `\` + newline is a line continuation — still one simple command (an
    # escaped backslash `\\` before the newline is not).
    cmd = _LINE_CONTINUATION_RE.sub(r"\1 ", cmd)
    cmd = _ASK_COMMENT_RE.sub("", cmd).strip()
    # A lone trailing `;` is not chaining; drop it and re-check.
    while cmd.endswith(";"):
        cmd = cmd[:-1].rstrip()
    if allow_cd:
        cmd = _CD_PREFIX_RE.sub("", cmd, count=1)
    if not cmd:
        return False, "empty command"
    if _ASK_CONTROL_RE.match(cmd):
        return False, "shell control structure"
    m = _ASK_FORBIDDEN_RE.search(cmd)
    if m:
        return False, f"contains {m.group(0)!r}"
    if len(_tool_word_re(tool).findall(cmd)) != 1:
        return False, f"must invoke {tool} exactly once"
    if not re.match(rf"^{re.escape(tool)}(?:\s|$)", cmd):
        return False, f"must start with {tool}"
    return True, ""


def _ask_rejection_text(reason: str) -> str:
    return (
        f"[dra-ask] 问题未送达：该命令不是独立的简单命令（{reason}）。\n"
        "用户没有看到这个问题；沙箱已经执行了这一整行命令，所以 dra-ask 后面的内容"
        "可能在答案产生前就运行了。\n"
        "请单独重新运行（不要管道、重定向、heredoc、后台 &、循环/条件、"
        "&& / || / ; / 换行串联或命令替换）：\n"
        '  dra-ask "question" [--options "A|B|C"] [--timeout N] [--default "text"]'
    )


def _render_tool_result(exit_code: int, stdout: str = "", stderr: str = "",
                        look_notes: Optional[List[str]] = None,
                        stdout_spill: Optional[str] = None,
                        stderr_spill: Optional[str] = None) -> str:
    """The standard `{exit_code, stdout, stderr}` tool-result JSON. Both
    streams are clipped first (head + tail, `clip_output`; a `*_spill` path
    names the file holding that stream in full) and the dra-look notes
    appended after, so a chatty stderr can never cut them off."""
    stdout = clip_output(stdout, config.tool_stdout_max_length, stdout_spill)
    stderr = clip_output(stderr, config.tool_stderr_max_length, stderr_spill)
    if look_notes:
        stderr = (stderr + "\n" if stderr else "") + "\n".join(look_notes)
    return json.dumps({
        "exit_code": exit_code, "stdout": stdout, "stderr": stderr,
    }, indent=2, ensure_ascii=False)


def _usage_num(value) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return int(value)


def fold_usage(acc: Dict[str, int], usage) -> None:
    """Fold one model round's usage into `acc` — a dict with the keys
    prompt_tokens / completion_tokens / total_tokens / cached_tokens /
    image_tokens.

    Tolerant on purpose: providers differ in shape (pydantic object vs plain
    dict) and in which fields they report. Cached tokens have three spellings —
    top-level `prompt_cache_hit_tokens` (DeepSeek's own), OpenAI-style
    `prompt_tokens_details.cached_tokens`, and top-level `cached_tokens` (our
    own accumulator shape, used by bubbled sub-agent totals) — and they all name
    the SAME quantity, so the maximum is taken, never the sum. DeepSeek reports
    the first two *together*: summing them double-counted every turn (observed:
    673K cached against a 362K total, which is impossible — cached is a subset
    of prompt). Image tokens follow the same rule. DeepSeek does not currently
    break image tokens out at all — that counter then stays 0 and the UI simply
    omits it, no code change needed if that changes. Anything unrecognized is
    dropped, never raised.

    Shared by AgentLoop (main-agent rounds) and the sub-agent usage markers so
    the two paths can never disagree about what a usage payload means.
    """
    if usage is None:
        return
    if hasattr(usage, "model_dump"):
        try:
            usage = usage.model_dump()
        except Exception:
            return
    if not isinstance(usage, dict):
        return

    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        acc[key] += _usage_num(usage.get(key))

    details = usage.get("prompt_tokens_details")
    # max, not sum — see the docstring: DeepSeek sends two spellings of the
    # same number in one payload.
    cached = _usage_num(usage.get("prompt_cache_hit_tokens"))
    cached = max(cached, _usage_num(usage.get("cached_tokens")))
    if isinstance(details, dict):
        cached = max(cached, _usage_num(details.get("cached_tokens")))
    acc["cached_tokens"] += cached

    image = _usage_num(usage.get("image_tokens"))
    if isinstance(details, dict):
        image = max(image, _usage_num(details.get("image_tokens")))
    acc["image_tokens"] = acc.get("image_tokens", 0) + image


# ── execute_bash `description` ──────────────────────────────────────────────
# The model's own label for a call: display text and nothing else. Whether a
# command is a search, a sub-agent, an ask or a desktop action — and every
# marker dispatch — is read from the command itself (_command_invokes_tool),
# never from what the model says it does.
DESCRIPTION_MAX = 120


def tool_description(value: Any) -> str:
    """A description fit for the UI: one line, redacted, at most
    DESCRIPTION_MAX characters; "" for anything that is not a usable string."""
    if not isinstance(value, str):
        return ""
    text = " ".join(value.split())
    if not text:
        return ""
    text = redact_secrets(text)
    return text if len(text) <= DESCRIPTION_MAX else text[:DESCRIPTION_MAX - 1] + "…"


# ── A tool call to a name that is not a tool ────────────────────────────────
# Models sometimes call one of our CLIs as if it were a function tool: on
# Qwen3.8 (to 2026-11-16) 61 of 10,956 calls — {"path": …} to `dra-look`,
# {"url": …} to `dra-open-url`, {"question": …} to `dra-ask` (the user never
# saw that question). The call is never run (mapping its arguments onto a
# command line would be a guess, and a question to the user must be asked on
# purpose); the reply says how to run it, and the feed shows it was not run.
# Mirrored in cli_tools/dra_subagent.py (drift-guarded).
CLI_TOOL_NAMES = ("dra-search", "dra-open-url", "dra-subagent", "dra-agents", "dra-look",
                  "dra-desktop", "dra-computer-use", "dra-ask", "dra-schedule", "dra-mcp", "dra-tools",
                  "dra-notify", "dra-later", "dra-watch", "dra-task")


def unknown_tool_message(name: Any, available: str = "execute_bash, edit_file") -> str:
    msg = f"Unknown tool {name!r}; available tools: {available}."
    cli = str(name or "").strip().replace("_", "-")
    if cli in CLI_TOOL_NAMES:
        msg += (f" `{cli}` is a command-line program, not a tool: run it with execute_bash, "
                f"e.g. {{\"command\": \"{cli} ...\"}} (`dra-tools` shows every command's usage).")
    return msg


def unknown_call_display(name: Any, args: Any) -> str:
    """What the feed shows for such a call: marked as not run, then the
    arguments as JSON (not a Python repr)."""
    if isinstance(args, dict) and "_malformed_arguments" in args:
        body = str(args["_malformed_arguments"])
    else:
        try:
            body = json.dumps(args, ensure_ascii=False)
        except (TypeError, ValueError):
            body = str(args)
    return f"[未调用] {name} {body}"
