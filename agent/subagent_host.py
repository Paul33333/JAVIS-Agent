"""
Host-side sub-agent execution (`config.subagent_mode == "host"`).

Why this exists
---------------
In the default "sandbox" mode a sub-agent is the in-sandbox CLI
(cli_tools/dra_subagent.py), which calls the model API itself, and
dispatch_bash is a plain pass-through to execute_bash_async. But the model API
may be unreachable from the sandbox's egress (e.g. a model server on this machine or its network). The backend host
CAN reach it, so when a bash command invokes `dra-subagent` we
intercept it here: the LLM loop runs on the host (AsyncOpenAI), every bash
the sub-agent issues still executes in the SAME sandbox via
execute_bash_async, and redirects (`> file`) are written back into the
sandbox. The CLI surface for the main agent is unchanged.

Anything that does not match the supported grammar runs through the normal
in-sandbox path (cli_tools/dra_subagent.py) untouched — that is the
fallback, and it is what happens when the command uses pipes, heredocs,
command substitution, or an unknown flag.

Only `dra-subagent` is intercepted. dra-look / dra-ask / dra-desktop /
dra-computer-use are ordinary sandbox commands: their stubs print a
`__DRA_*__` marker and AgentLoop.execute_tool acts on it (markers.py), the same protocol
in both modes — none of them needs the model API.

Supported grammar (everything else falls back to the sandbox CLI):
    dra-subagent NAME --task "..." [--context "..."] [--output json]
                      [--timeout N] [> file | >> file] [2>&1 | 2> file]

Commands are combined with `;`, newlines, `&` (background) + `wait`, and
`&&` / `||`. Non-sub-agent commands must be single simple commands (no
pipes). Backgrounded commands run concurrently; `wait` (or end of command)
drains them and appends their output in schedule order.
"""

import asyncio
import base64
import importlib.util
import json
import os
import re
import shlex
import time
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from agent import subagent_trace
from agent.markers import _command_invokes_tool, extract_look_markers, fold_usage
from agent.vision import VisionWindow, eviction_note, redact_data_urls
from core.config import config, logger, redact_secrets, thinking_kwargs
from core.data_layout import CHECKOUT
from sandbox.sandbox_manager import (
    _get_command_timeout,
    attach_image,
    edit_file_async,
    execute_bash_async,
    save_compacted_record,
    spill_tool_output,
)
from shared.context_compaction import clip_output

# ---------------------------------------------------------------------------
# Reuse the CLI's prompt templates / tool schema so the host loop and the
# in-sandbox fallback can never drift apart. dra_subagent.py stays
# self-contained (it is uploaded into the sandbox), so import it by path.
# ---------------------------------------------------------------------------
_CLI_PATH = os.path.join(CHECKOUT, "cli_tools", "dra_subagent.py")
_spec = importlib.util.spec_from_file_location("dra_subagent_cli", _CLI_PATH)
_CLI = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_CLI)



class _ParseError(Exception):
    pass


# ---------------------------------------------------------------------------
# Tokenizer — quote-aware. Emits word / sep / redir tokens with raw spans.
# Raises _ParseError on constructs we refuse to interpret (fallback trigger).
# ---------------------------------------------------------------------------

def _continuation_len(cmd: str, i: int) -> int:
    """Length of a `\\` + newline line continuation at `cmd[i]`, else 0."""
    if cmd.startswith("\\\n", i):
        return 2
    if cmd.startswith("\\\r\n", i):
        return 3
    return 0


def _is_seconds(word: str) -> bool:
    """A whole number of seconds `int()` accepts. `str.isdigit()` alone also
    passes Unicode digits like `²`, on which `int()` raises."""
    return word.isascii() and word.isdigit()


def _tokenize(cmd: str):
    toks = []
    i, n = 0, len(cmd)
    while i < n:
        c = cmd[i]
        if c in " \t":
            i += 1
            continue
        if c == "\\" and _continuation_len(cmd, i):
            # `\` + newline between words is a line continuation — whitespace,
            # not a word (it used to become a "\n" word that shifted flags).
            i += _continuation_len(cmd, i)
            continue
        if c == "\n":
            toks.append(("sep", "\n", i, i + 1))
            i += 1
            continue
        if c == ";":
            toks.append(("sep", ";", i, i + 1))
            i += 1
            continue
        if c == "&":
            if i + 1 < n and cmd[i + 1] == "&":
                toks.append(("sep", "&&", i, i + 2))
                i += 2
            else:
                toks.append(("sep", "&", i, i + 1))
                i += 1
            continue
        if c == "|":
            if i + 1 < n and cmd[i + 1] == "|":
                toks.append(("sep", "||", i, i + 2))
                i += 2
            else:
                toks.append(("sep", "|", i, i + 1))
                i += 1
            continue
        if c == "$" and i + 1 < n and cmd[i + 1] == "(":
            raise _ParseError("command substitution")
        if c == "`":
            raise _ParseError("backticks")
        if c == "<":
            raise _ParseError("input redirect / heredoc")
        if c in ">&":
            j = i
            while j < n and cmd[j] in ">&":
                j += 1
            run = cmd[i:j]
            fd = "1"
            # fd prefix only counts when the digit is glued to the operator
            # (`2>&1`), never `echo 2 > f` — which is an argument + redirect.
            if toks and toks[-1][0] == "word" and toks[-1][1].isdigit() \
                    and toks[-1][3] == i:
                fd = toks[-1][1]
                if fd not in ("1", "2"):
                    raise _ParseError("unsupported fd")
                toks.pop()
            toks.append(("redir", (fd, run), i, j))
            i = j
            continue
        # word — quoted or bare
        start = i
        buf = []
        while i < n:
            c = cmd[i]
            if c in " \t\n;|&<>":
                break
            if c == '"':
                i += 1
                while i < n and cmd[i] != '"':
                    if cmd[i] == "\\" and _continuation_len(cmd, i):
                        i += _continuation_len(cmd, i)
                        continue
                    if cmd[i] == "\\" and i + 1 < n and cmd[i + 1] in ('"', "\\"):
                        buf.append(cmd[i + 1])
                        i += 2
                        continue
                    buf.append(cmd[i])
                    i += 1
                if i >= n:
                    raise _ParseError("unterminated double quote")
                i += 1
                continue
            if c == "'":
                i += 1
                while i < n and cmd[i] != "'":
                    buf.append(cmd[i])
                    i += 1
                if i >= n:
                    raise _ParseError("unterminated single quote")
                i += 1
                continue
            if c == "\\" and _continuation_len(cmd, i):
                i += _continuation_len(cmd, i)  # bash joins the two halves
                continue
            if c == "\\" and i + 1 < n:
                buf.append(cmd[i + 1])
                i += 2
                continue
            buf.append(c)
            i += 1
        if not buf:
            raise _ParseError("empty word")
        toks.append(("word", "".join(buf), start, i))
    return toks


# ---------------------------------------------------------------------------
# Plan structures
# ---------------------------------------------------------------------------

def _make_cmd(toks, raw_cmd, connector):
    """Build a command object from its tokens. Returns None on unsupported
    constructs (→ whole-command fallback)."""
    words: List[str] = []
    out_redirect = None   # (path, append: bool)
    err_redirect = None   # (path, append: bool) | ("dup1", False)
    i = 0
    while i < len(toks):
        kind, val, start, end = toks[i]
        if kind == "word":
            words.append(val)
            i += 1
        elif kind == "redir":
            fd, run = val
            if i + 1 >= len(toks) or toks[i + 1][0] != "word":
                return None
            target = toks[i + 1][1]
            i += 2  # consume redirect operator + target word
            append = ">>" in run
            # `2>&1`: the tokenizer folded the & into the operator run
            # ("2>" + ">&"), so a bare digit target here means "&<digit>".
            if "&" in run:
                target = "&" + target
            if target.startswith("&") and target[1:].isdigit():
                if fd == "2" and target == "&1":
                    if err_redirect is not None:
                        return None
                    err_redirect = ("dup1", False)
                else:
                    return None
            else:
                entry = (target, append)
                if fd == "1":
                    if out_redirect is not None:
                        return None
                    out_redirect = entry
                elif fd == "2":
                    if err_redirect is not None:
                        return None
                    err_redirect = entry
                else:
                    return None
        else:
            return None
    if not words:
        return None
    raw = raw_cmd[toks[0][2]:toks[-1][3]]
    cmd = {"type": "plain", "words": words, "raw": raw, "connector": connector}

    if words == ["wait"] and out_redirect is None and err_redirect is None:
        cmd["type"] = "wait"
        return cmd

    if words[0] == "dra-subagent":
        name = None
        task = None
        context = None
        output = "text"
        timeout = None
        background = False
        it = 1
        while it < len(words):
            w = words[it]
            if w == "--background":
                background = True
                it += 1
            elif w == "--task":
                if task is not None or it + 1 >= len(words):
                    return None
                task = words[it + 1]
                it += 2
            elif w == "--context":
                if it + 1 >= len(words):
                    return None
                context = words[it + 1]
                it += 2
            elif w == "--output":
                if it + 1 >= len(words) or words[it + 1] not in ("text", "json"):
                    return None
                output = words[it + 1]
                it += 2
            elif w == "--timeout":
                if it + 1 >= len(words) or not _is_seconds(words[it + 1]):
                    return None
                timeout = int(words[it + 1])
                it += 2
            elif w.startswith("--"):
                return None  # unknown flag → fallback
            else:
                if name is not None:
                    return None  # more than one positional
                name = w
                it += 1
        if not name or not task:
            return None
        if background:
            # Not intercepted: the in-sandbox CLI only prints the
            # __DRA_BG_AGENT__ marker and the main loop starts the job.
            return cmd
        cmd.update({
            "type": "subagent", "name": name, "task": task,
            "context": context, "output": output, "timeout": timeout,
            "out_redirect": out_redirect, "err_redirect": err_redirect,
        })
        return cmd

    return cmd


def parse_command(cmd: str) -> Optional[List[Dict[str, Any]]]:
    """Parse a bash command into a list of lists (each a dict with 'cmds'
    and 'bg'). Returns None when the command is outside the supported
    grammar — callers then run it in the sandbox as-is."""
    try:
        toks = _tokenize(cmd)
    except _ParseError:
        return None
    if not toks:
        return None

    lists: List[Dict[str, Any]] = []
    cur_list: Optional[Dict[str, Any]] = None
    cur_toks: List[tuple] = []
    connector = None

    def flush_cmd():
        nonlocal cur_toks, connector
        if cur_toks:
            c = _make_cmd(list(cur_toks), cmd, connector)
            if c is None:
                return False
            cur_list["cmds"].append(c)
        cur_toks = []
        connector = None
        return True

    def new_list():
        nonlocal cur_list
        cur_list = {"cmds": [], "bg": False}
        lists.append(cur_list)

    for tok in toks:
        kind, val = tok[0], tok[1]
        if kind == "sep":
            if val == "|":
                return None
            if val in (";", "\n", "&"):
                if not flush_cmd():
                    return None
                if val == "&" and cur_list:
                    cur_list["bg"] = True
                new_list()
            elif val in ("&&", "||"):
                if not flush_cmd():
                    return None
                connector = val
        else:
            if cur_list is None:
                new_list()
            cur_toks.append(tok)
    if not flush_cmd():
        return None
    # drop empty lists (stray separators)
    lists = [l for l in lists if l["cmds"]]
    return lists or None


# ---------------------------------------------------------------------------
# Host-side sub-agent loop
# ---------------------------------------------------------------------------

def _look_label(path: str) -> str:
    """Workspace-relative, scrubbed name of a looked-at image (eviction
    stubs/notes land in the model context) — same as agent_loop._look_label."""
    rel = path[len("/home/user/"):] if path.startswith("/home/user/") else path
    return redact_secrets(rel)


def _safe_agent_name(name: str) -> str:
    return re.sub(r'[^\w\u4e00-\u9fff-]', '_', name)[:50]


def _msg_to_dict(msg) -> dict:
    d = {"role": msg.role, "content": msg.content or ""}
    if msg.tool_calls:
        d["tool_calls"] = [
            {
                "id": tc.id,
                "type": "function",
                "function": {
                    "name": tc.function.name,
                    "arguments": tc.function.arguments,
                },
            }
            for tc in msg.tool_calls
        ]
    return d


def _format_cli_output(res: Dict[str, Any], output: str) -> str:
    """Render the result exactly like the in-sandbox CLI does, so the main
    agent (and its prompts) see an identical shape either way."""
    if output == "json":
        # token_usage is internal bookkeeping for the turn's stats — the
        # in-sandbox CLI never emits it, so keep the two shapes identical.
        return json.dumps(
            {k: v for k, v in res.items() if k != "token_usage"},
            indent=2, ensure_ascii=False,
        )
    lines = [f"=== Sub-Agent: {res.get('_name', '')} ==="]
    if res.get("execution_time"):
        lines.append(f"Time: {res['execution_time']}")
    if res.get("tool_calls_count"):
        lines.append(f"Tool calls count: {res['tool_calls_count']}")
    if res.get("work_dir"):
        lines.append(f"Work directory: {res['work_dir']}")
    lines.append("---")
    lines.append(res.get("result", "No result returned."))
    return "\n".join(lines)


_SKILL_MARK = "@@DRA_SKILL@@"
_MCP_MARK = "@@DRA_MCP@@"
_SKILLS_PROBE = (
    "for f in /home/user/skills/*/SKILL.md; do [ -f \"$f\" ] || continue; "
    f"printf '\\n{_SKILL_MARK} %s\\n' \"$(basename \"$(dirname \"$f\")\")\"; head -c 3000 \"$f\"; "
    "done 2>/dev/null; "
    # The MCP connector list (MCP_CONFIG), after the skills — last section.
    f"if [ -f {_CLI.MCP_CONFIG} ]; then printf '\\n{_MCP_MARK}\\n'; head -c 65536 {_CLI.MCP_CONFIG}; fi; true"
)


def _split_skills_probe(stdout: str):
    """(TODO.md text, [(skill name, description)], MCP config text) from the
    combined probe."""
    stdout, _, mcp_text = stdout.partition(f"\n{_MCP_MARK}\n")
    parts = stdout.split(f"\n{_SKILL_MARK} ")
    entries = []
    for chunk in parts[1:]:
        name, _, text = chunk.partition("\n")
        if name.strip():
            entries.append(_CLI.skill_entry(name.strip(), text))
    return parts[0], entries, mcp_text


def _parallel_bash_call(tc) -> bool:
    """May this tool call join a parallel group? A well-formed execute_bash
    only (edit_file and anything malformed are barriers)."""
    if getattr(tc.function, "name", None) != "execute_bash":
        return False
    try:
        return isinstance(json.loads(tc.function.arguments), dict)
    except (json.JSONDecodeError, TypeError):
        return False


async def run_subagent_host(sbx, agent_name: str, task: str, context: Optional[str] = None,
                            envs: Optional[Dict[str, str]] = None,
                            overall_timeout: Optional[int] = None,
                            max_tool_calls: Optional[int] = None,
                            depth: int = 0,
                            read_only_dirs=(),
                            resume_path: Optional[str] = None) -> Dict[str, Any]:
    """Run one sub-agent: LLM loop on the host, bash in the sandbox.

    Its steps are reported live into the current trace link (if any) — the
    `end` event is guaranteed here, whatever way the loop leaves.
    """
    tracer = subagent_trace.AgentTracer(subagent_trace.current(), agent_name, task,
                                        resumed=bool(resume_path))
    try:
        res = await _run_subagent_host(
            sbx, agent_name, task, context=context, envs=envs,
            overall_timeout=overall_timeout, max_tool_calls=max_tool_calls,
            depth=depth, read_only_dirs=read_only_dirs, resume_path=resume_path,
            tracer=tracer)
    except asyncio.CancelledError:
        tracer.end("cancelled", tracer.tool_calls, "")
        raise
    except Exception as e:
        tracer.end("error", tracer.tool_calls, f"SubAgent execution error: {e}")
        raise
    tracer.end(res.pop("_trace_status", "done"), int(res.get("tool_calls_count") or 0),
               str(res.get("result") or ""))
    return res


async def _run_subagent_host(sbx, agent_name: str, task: str, context: Optional[str] = None,
                             envs: Optional[Dict[str, str]] = None,
                             overall_timeout: Optional[int] = None,
                             max_tool_calls: Optional[int] = None,
                             depth: int = 0,
                             read_only_dirs=(),
                             resume_path: Optional[str] = None,
                             tracer: Optional[subagent_trace.AgentTracer] = None) -> Dict[str, Any]:
    """The loop of `run_subagent_host`.

    `resume_path`: a `.session.json` a finished sub-agent left behind (either
    sub-agent mode writes the same format) — continue it with `task` as the
    follow-up instruction, in its own work dir (`dra-agents send`).

    `read_only_dirs` are the turn's managed root dirs (the project mirror):
    the sub-agent's edit_file writes from the host, where e2b's files.write
    ignores their `chmod a-w`, so they must be refused like the main agent's.

    Returns {result, tool_calls_count, execution_time, work_dir, exit_code}.
    LLM errors are reported as a result string (CLI parity); only hard
    infra failures raise.
    """
    from agent.agent_loop import (  # deferred: avoid import cycle
        call_model_with_retries,
        get_async_client,
    )

    model = config.subagent_model_name
    client = get_async_client(model)
    max_tokens = config.subagent_max_tokens
    if max_tool_calls is None:
        max_tool_calls = config.subagent_max_tool_calls
    # The same wall-clock budget as the in-sandbox CLI: `--timeout` defaults
    # to it and is clamped to it.
    if overall_timeout is None:
        overall_timeout = config.subagent_max_timeout
    overall_timeout = min(overall_timeout, config.subagent_max_timeout)

    start = time.time()
    deadline = start + overall_timeout
    label = f"Sub-agent {agent_name}"
    work_dir = f"/home/user/agents/{_safe_agent_name(agent_name)}_{uuid.uuid4().hex[:8]}"
    # DRA_IN_SUBAGENT tells the dra-desktop / dra-computer-use / dra-ask stubs
    # they run inside a sub-agent: only the MAIN agent's loop acts on those
    # markers, so the stubs refuse with an explanation instead of printing a
    # line nothing would ever execute (same contract as the main line's
    # in-sandbox dra_subagent._run_shell). dra-look still works: this loop
    # reads its marker below.
    # DRA_SUBAGENT_DEPTH: this sub-agent's level (depth 0 = started by the
    # main agent = level 1). Its commands' sub-agents are one level below —
    # enforced in dispatch_bash, and by the CLI itself if one falls back to
    # the sandbox.
    level = depth + 1
    sub_envs = {**(envs or {}), "DRA_IN_SUBAGENT": "1", "DRA_SUBAGENT_DEPTH": str(level)}

    # The latest workspace manifest of the bash this sub-agent runs bubbles
    # up to the main agent's live tree. (Its deliverables need no relay: every
    # inner execute_bash_async scan feeds the turn's uploader directly.)
    side: Dict[str, Any] = {"workspace_files": None}

    def absorb(r: Dict[str, Any]):
        if r.get("workspace_files") is not None:
            side["workspace_files"] = r["workspace_files"]

    if resume_path:
        try:
            raw = await asyncio.to_thread(sbx.files.read, resume_path)
            session = json.loads(raw)
            work_dir = session["work_dir"]
            messages = list(session["messages"])
        except Exception as e:
            raise RuntimeError(f"cannot resume from {resume_path}: {e}")
        messages.append({"role": "user", "content": _CLI.followup_message(task, max_tool_calls)})
    else:
        mkdir_r = await execute_bash_async(
            sbx, f"mkdir -p {work_dir} /home/user/logs/subagents", timeout=60, envs=envs
        )
        absorb(mkdir_r)
        # One command reads TODO.md AND the head of every mirrored SKILL.md: the
        # prompt is built here on the host, which cannot list the sandbox's
        # skills/ (the in-sandbox CLI reads it directly — same block either way).
        todo_r = await execute_bash_async(
            sbx, "cat /home/user/TODO.md 2>/dev/null | head -100; " + _SKILLS_PROBE, timeout=30, envs=envs
        )
        absorb(todo_r)
        todo_out, skills_out, mcp_out = _split_skills_probe(todo_r.get("stdout") or "")
        todo_content = todo_out.strip()[:2000] or "(empty)"

        extra_instructions = (
            f"You are a specialized agent named '{agent_name}'. "
            "Adapt your expertise and approach based on your name and the task given. "
            "Cite sources using ([Title](URL)) format when necessary. "
            "Save all outputs to your designated work directory."
        )
        system_prompt = _CLI.SUBAGENT_SYSTEM_PROMPT.format(
            agent_type=agent_name,
            # Built on the host: today in the SANDBOX's zone, not the host's.
            current_date=(f"{datetime.now(ZoneInfo(config.sandbox_timezone)):%Y-%m-%d} "
                          f"(time zone {config.sandbox_timezone})"),
            tool_intro=_CLI.TOOL_INTRO_EDIT if _CLI._fe is not None else _CLI.TOOL_INTRO_BASH,
            file_tips=(_CLI.FILE_TIPS_EDIT if _CLI._fe is not None
                       else _CLI.FILE_TIPS_BASH).format(work_dir=work_dir),
            workspace_awareness=_CLI.WORKSPACE_AWARENESS.format(work_dir=work_dir),
            extra_instructions=extra_instructions,
            work_dir=work_dir,
            max_tool_calls=max_tool_calls,
        )
        system_prompt += _CLI.skills_prompt_block(skills_out)
        system_prompt += _CLI.mcp_prompt_block(mcp_out)
        system_prompt += _CLI.depth_note(level, config.subagent_max_depth)
        system_prompt += f"""
## Current Workspace State

### TODO.md (first 100 lines):
```
{todo_content}
```

Your work directory: {work_dir}
Complete this task:
{task}
"""
        if context:
            system_prompt += f"\n\nAdditional context: {context}"

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"请完成以下任务：\n{task}"},
        ]

    tool_calls_count = 0
    final_result = ""
    # Vision (host loop = this sub-agent is natively multimodal): dra-look
    # images are attached into this loop's own messages only, through the
    # same rolling window as the main agent (images ride every later round;
    # the oldest are evicted to make room, never "budget exhausted").
    sub_vision = VisionWindow()
    # Token accounting for THIS sub-agent's own model rounds plus any nested
    # sub-agents (bubbling up through their dispatch_bash results). Folded
    # into the result so the main agent's turn total stays complete.
    usage_acc = {
        "prompt_tokens": 0, "completion_tokens": 0,
        "total_tokens": 0, "cached_tokens": 0, "image_tokens": 0,
    }

    # Same compaction as the main loop: a sub-agent's own context can fill
    # up just as well (80 rounds, 100k-char tool outputs). Its sandbox work
    # dir stays untouched; only its message list is compressed.
    from shared.context_compaction import ContextMeter, compact_messages
    meter = ContextMeter(model, max_tokens)
    compaction_log: List[Dict[str, Any]] = []

    if tracer is None:
        tracer = subagent_trace.AgentTracer(None, agent_name, task)
    trace_status = "done"
    round_no = 0

    while tool_calls_count < max_tool_calls:
        elapsed = time.time() - start
        if elapsed > overall_timeout:
            final_result = _CLI.stopped_early_result(f"Sub-agent timed out after {elapsed:.0f}s", messages, work_dir)
            trace_status = "timeout"
            break
        if meter.compactions < config.context_max_compactions and meter.needs_compaction(messages):
            async def _save(text, _sbx=sbx):
                return await save_compacted_record(_sbx, text)

            res = await compact_messages(client, model, messages, head_len=2,
                                         usage_acc=usage_acc, on_usage=fold_usage,
                                         tail_budget_tokens=meter.tail_budget(),
                                         chars_per_token=meter.chars_per_token,
                                         archive=_save)
            if res:
                meter.compactions += 1
                meter.after_compaction()
                sub_vision.resync(messages)  # folded rounds took their images along
                # Metadata only — the note text is in this sub-agent's own
                # message list, which the sandbox log JSON below dumps (and
                # which the host log line reports the size of).
                compaction_log.append({k: v for k, v in res.items() if k != "note"})
                logger.info(
                    f"🧠 Sub-agent {agent_name} context compacted ({res['mode']}): "
                    f"{res['rounds']} rounds → {res.get('note_chars', 0)}-char note")
        round_max = meter.round_max_tokens(messages)
        meter.before_request(messages)
        try:
            response = await call_model_with_retries(
                client, deadline, label,
                model=model,
                messages=messages,
                tools=_CLI.TOOLS_DEFINITION,
                max_tokens=round_max,
                **thinking_kwargs(model, False),
            )
        except Exception as e:
            final_result = _CLI.stopped_early_result(f"SubAgent API error: {e}", messages, work_dir)
            trace_status = "error"
            break
        fold_usage(usage_acc, getattr(response, "usage", None))
        meter.observe_usage(getattr(response, "usage", None))
        assistant_msg = response.choices[0].message
        messages.append(_msg_to_dict(assistant_msg))

        if assistant_msg.tool_calls:
            # Same parallel rounds as the main loop: a run of consecutive
            # well-formed execute_bash calls starts its dispatches together
            # (each started when the run is reached — an edit_file is a
            # barrier); results are processed and appended in call order.
            calls = list(assistant_msg.tool_calls)
            round_no += 1
            tracer.text(round_no, assistant_msg.content)
            prestarted: Dict[int, Any] = {}
            started_at: Dict[int, float] = {}
            group_end = 0
            try:
                for k, tc in enumerate(calls):
                    tool_calls_count += 1
                    if config.parallel_tool_calls and k >= group_end and _parallel_bash_call(tc):
                        group_end = k + 1
                        while group_end < len(calls) and _parallel_bash_call(calls[group_end]):
                            group_end += 1
                        if group_end - k > 1:
                            for j in range(k, group_end):
                                args_j = json.loads(calls[j].function.arguments)
                                cmd_j = args_j.get("command", "")
                                tracer.tool(calls[j].id, "execute_bash", cmd_j, args_j.get("description"))
                                started_at[j] = time.time()
                                prestarted[j] = asyncio.ensure_future(subagent_trace.under(
                                    tracer.child(calls[j].id),
                                    lambda cmd_j=cmd_j: dispatch_bash(
                                        sbx, cmd_j, timeout=_get_command_timeout(cmd_j),
                                        envs=sub_envs, depth=depth + 1,
                                        read_only_dirs=read_only_dirs)))
                    try:
                        func_args = json.loads(tc.function.arguments)
                    except json.JSONDecodeError:
                        tracer.tool(tc.id, tc.function.name, tc.function.arguments or "")
                        tracer.result(tc.id, {"exit_code": -1, "stderr": "Tool argument JSON decode failed."}, 0)
                        messages.append({
                            "role": "tool", "tool_call_id": tc.id,
                            "content": json.dumps({
                                "exit_code": -1, "stdout": "",
                                "stderr": "Tool argument JSON decode failed.",
                            }, ensure_ascii=False),
                        })
                        continue
                    if k not in started_at:
                        tracer.tool(tc.id, tc.function.name,
                                    _CLI._trace_command(tc.function.name, func_args),
                                    func_args.get("description") if tc.function.name == "execute_bash"
                                    and isinstance(func_args, dict) else None)
                        started_at[k] = time.time()
                    if tc.function.name == "execute_bash":
                        bash_cmd = func_args.get("command", "")
                        kept_imgs: List[Dict[str, Any]] = []
                        img_note = ""
                        try:
                            r = await (prestarted.pop(k) if k in prestarted else subagent_trace.under(
                                tracer.child(tc.id),
                                lambda: dispatch_bash(
                                    sbx, bash_cmd,
                                    timeout=_get_command_timeout(bash_cmd),
                                    envs=sub_envs, depth=depth + 1,
                                    read_only_dirs=read_only_dirs,
                                )))
                            absorb(r)
                            # A nested dra-subagent in this bash ran its own model
                            # rounds — fold its usage in before it only exists in
                            # the tool-response text.
                            if r.get("token_usage"):
                                fold_usage(usage_acc, r["token_usage"])
                            # dra-look images issued by THIS sub-agent: consumed
                            # here into its own visual context and stopped — they
                            # must not bubble into the main agent's context too.
                            # Markers come out of the RAW streams (before the
                            # truncation below) and from both (`2>&1`).
                            r["stdout"], out_looks = extract_look_markers(r.get("stdout") or "")
                            r["stderr"], err_looks = extract_look_markers(r.get("stderr") or "")
                            notes = []
                            evicted: List[str] = []
                            seen = set()
                            for marker in out_looks + err_looks:
                                path = marker.get("path")
                                if not isinstance(path, str) or not path or path in seen:
                                    continue
                                seen.add(path)
                                part, err = await attach_image(sbx, path, sub_envs)
                                if err or not part:
                                    notes.append(f"[dra-look: {err}]")
                                    continue
                                ok, ev = sub_vision.admit(part, _look_label(path), messages)
                                evicted += ev
                                if ok:
                                    kept_imgs.append(part)
                                else:
                                    notes.append(f"[dra-look: {path} not attached — too large "
                                                 "for the visual context; rely on the textual output]")
                            # this batch may have evicted its own earlier images
                            kept_imgs = [p for p in kept_imgs if sub_vision.is_live(p)]
                            if evicted:
                                notes.append(eviction_note(evicted))
                            img_note = "\n".join(notes)
                        except Exception as e:
                            r = {"exit_code": -1, "stdout": "", "stderr": f"Sandbox error: {e}"}
                        stdout = r.get("stdout") or ""
                        stderr = r.get("stderr") or ""
                        # Head + tail; the whole stream saved in the sandbox when
                        # it does not fit (same contract as the main agent).
                        stdout = clip_output(stdout, config.tool_stdout_max_length,
                                             await spill_tool_output(sbx, stdout, "stdout"))
                        stderr = clip_output(stderr, config.tool_stderr_max_length,
                                             await spill_tool_output(sbx, stderr, "stderr"))
                        if img_note:
                            stderr = (stderr + "\n" if stderr else "") + img_note
                        tracer.result(tc.id, {"exit_code": r.get("exit_code", -1),
                                              "stdout": stdout, "stderr": stderr},
                                      time.time() - started_at[k])
                        tool_json = json.dumps({
                            "exit_code": r.get("exit_code", -1),
                            "stdout": stdout, "stderr": stderr,
                        }, ensure_ascii=False)
                        # Tool messages may carry image parts (vision.md).
                        content: Any = ([{"type": "text", "text": tool_json}] + kept_imgs
                                        if kept_imgs else tool_json)
                        messages.append({
                            "role": "tool", "tool_call_id": tc.id,
                            "content": content,
                        })
                    elif tc.function.name == "edit_file":
                        # Same host-side edit as the main agent's (redacted, its
                        # outputs/ writes uploaded) — absorbed like a bash result.
                        if isinstance(func_args, dict):
                            try:
                                # memories/ is the main agent's long-term memory:
                                # refused here even on a turn with no mirror yet.
                                r = await edit_file_async(
                                    sbx, func_args,
                                    read_only_dirs=set(read_only_dirs) | {config.sandbox_memory_dir})
                            except Exception as e:
                                r = {"exit_code": -1, "stdout": "", "stderr": f"Sandbox error: {e}"}
                            absorb(r)
                        else:
                            r = {"exit_code": 1, "stdout": "",
                                 "stderr": "edit_file arguments must be an object"}
                        tracer.result(tc.id, r, time.time() - started_at[k])
                        messages.append({
                            "role": "tool", "tool_call_id": tc.id,
                            "content": json.dumps({
                                "exit_code": r.get("exit_code", -1),
                                "stdout": clip_output(r.get("stdout") or "", config.tool_stdout_max_length),
                                "stderr": clip_output(r.get("stderr") or "", config.tool_stderr_max_length),
                            }, ensure_ascii=False),
                        })
                    else:
                        err = _CLI.unknown_tool_message(tc.function.name)
                        tracer.result(tc.id, {"exit_code": -1, "stderr": err}, 0)
                        messages.append({
                            "role": "tool", "tool_call_id": tc.id,
                            "content": json.dumps({"exit_code": -1, "stdout": "", "stderr": err},
                                                  ensure_ascii=False),
                        })
            finally:
                # cancelled / failed mid-round: no sibling keeps running
                for f in prestarted.values():
                    f.cancel()
                if prestarted:
                    await asyncio.gather(*prestarted.values(), return_exceptions=True)
        else:
            final_result = assistant_msg.content or ""
            break

    if not final_result and tool_calls_count >= max_tool_calls:
        trace_status = "limit"
        messages.append({"role": "user", "content": _CLI.closing_request("You've reached the tool call limit.")})
        try:
            response = await call_model_with_retries(
                client, max(deadline, time.time() + _CLI.SUMMARY_TIMEOUT), label,
                model=model, messages=messages, max_tokens=max_tokens,
                **thinking_kwargs(model, False),
            )
            fold_usage(usage_acc, getattr(response, "usage", None))
            final_result = _CLI.closing_result(response.choices[0].message.content, messages, work_dir)
        except Exception as e:
            final_result = _CLI.stopped_early_result(f"Error generating summary: {e}", messages, work_dir)

    max_len = config.subagent_result_max_length
    if len(final_result) > max_len:
        final_result = final_result[:max_len] + "\n...[truncated]"

    duration = time.time() - start
    res = {
        "result": final_result,
        "tool_calls_count": tool_calls_count,
        "execution_time": f"{duration:.2f}s",
        "work_dir": work_dir,
        "exit_code": 0,
        "_trace_status": trace_status,
    }
    if side["workspace_files"] is not None:
        res["workspace_files"] = side["workspace_files"]
    if usage_acc["total_tokens"] > 0:
        res["token_usage"] = usage_acc

    # The session `dra-agents send` continues from — same file and format as
    # the in-sandbox CLI writes.
    try:
        session_path = f"{work_dir}/{_CLI.SESSION_FILE}"
        await asyncio.to_thread(sbx.files.write, session_path, json.dumps({
            "agent_name": agent_name, "model": model, "work_dir": work_dir,
            "messages": _CLI.session_messages(messages)}, ensure_ascii=False))
        res["session"] = session_path
    except Exception as e:
        logger.warning(f"Sub-agent session write failed: {e}")

    # Log into the sandbox (picked up by the file scan → OSS, like the CLI).
    try:
        log_data = {
            "time": time.strftime("%Y-%m-%d, %H:%M:%S"),
            "agent_name": agent_name,
            "model_name": model,
            "task": task,
            "context": context,
            "work_dir": work_dir,
            "tool_calls_count": tool_calls_count,
            "execution_time": f"{duration:.2f}s",
            # dra-look images would balloon this JSON every nested sub-agent —
            # keep length markers, not the base64.
            "messages": redact_data_urls(messages),
            # Which rounds were folded away and, for a `trim` fallback, why
            # (the notes themselves are IN `messages` above).
            "compactions": compaction_log,
            "result": final_result,
        }
        log_path = f"/home/user/logs/subagents/{time.strftime('%Y%m%d_%H%M%S')}_{_safe_agent_name(agent_name)}.json"
        await asyncio.to_thread(sbx.files.write, log_path, json.dumps(log_data, ensure_ascii=False, indent=2))
    except Exception as e:
        logger.warning(f"Sub-agent log write failed: {e}")

    return res


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------

async def _write_redirect(sbx, path: str, data: str, append: bool, envs):
    if not data:
        return
    if append:
        b64 = base64.b64encode(data.encode("utf-8")).decode()
        await execute_bash_async(
            sbx, f"printf '%s' {shlex.quote(b64)} | base64 -d >> {shlex.quote(path)}",
            timeout=60, envs=envs,
        )
    else:
        await asyncio.to_thread(sbx.files.write, path, data)


class _Buf:
    """Per-list output accumulator. Each list (fg or bg) owns one, so
    concurrent background lists can't interleave into each other's text."""

    __slots__ = ("out", "err", "side", "usage")

    def __init__(self):
        self.out: List[str] = []
        self.err: List[str] = []
        self.side: Dict[str, Any] = {"workspace_files": None}
        self.usage: Dict[str, int] = {
            "prompt_tokens": 0, "completion_tokens": 0,
            "total_tokens": 0, "cached_tokens": 0,
        }

    def add(self, stdout: str, stderr: str, side: Dict[str, Any]):
        if stdout:
            self.out.append(stdout)
        if stderr:
            self.err.append(stderr)
        if side.get("workspace_files") is not None:
            self.side["workspace_files"] = side["workspace_files"]
        # Sub-agent token usage (each sub-agent's res folds exactly once, so
        # parallel bg lists can't double-count either).
        if side.get("token_usage"):
            fold_usage(self.usage, side["token_usage"])

    def render(self):
        # stdout is a byte stream: concatenate (parts already carry their
        # trailing newlines), no separator.
        return "".join(self.out), "".join(self.err), self.side, self.usage


async def dispatch_bash(sbx, command: str, timeout: int = 600,
                        envs: Optional[Dict[str, str]] = None,
                        depth: int = 0, read_only_dirs=()) -> Dict[str, Any]:
    """Execute a bash command, running any `dra-subagent` invocation host-side
    (LLM on the host, bash in the sandbox) when `config.subagent_mode` is
    "host". Everything else — including the marker-printing dra-look /
    dra-ask / dra-desktop / dra-computer-use stubs — runs through
    execute_bash_async; their markers stay in the output for the caller. In
    "sandbox" mode this is a plain pass-through (the CLI runs the sub-agent).
    Return shape == execute_bash_async.
    """
    link = subagent_trace.current()
    if config.subagent_mode == "host":
        from agent import subagent_bridge  # deferred: it imports this module
        bridge = subagent_bridge.current()
        if bridge is not None:
            # The command runs as written; `dra-subagent` in it asks the
            # backend over the bridge (subagent_bridge.py) — nothing to parse.
            return await bridge.run_command(
                sbx, command, timeout=timeout, envs=envs, level=depth,
                read_only_dirs=read_only_dirs, link=link)
    if config.subagent_mode != "host":
        if link is not None and _command_invokes_tool(command, "dra-subagent"):
            # The in-sandbox CLI reports its steps into a file we follow.
            return await subagent_trace.run_traced(
                sbx, link, envs,
                lambda e: execute_bash_async(sbx, command, timeout=timeout, envs=e))
        return await execute_bash_async(sbx, command, timeout=timeout, envs=envs)
    plan = parse_command(command)
    if plan is None:
        if _command_invokes_tool(command, "dra-subagent") and "--background" not in command:
            # A sub-agent invocation we could NOT intercept: it will run in
            # the sandbox, where a host-only model API is unreachable.
            # Log it (server-side diagnosis) and tell the model how to fix
            # the command shape so it can self-correct instead of retrying
            # the same broken form until it gives up.
            logger.warning(
                "subagent host-dispatch fell back to in-sandbox execution "
                f"(command outside supported grammar, depth={depth}): {command[:500]}"
            )
            r = await subagent_trace.run_traced(
                sbx, link, envs,
                lambda e: execute_bash_async(sbx, command, timeout=timeout, envs=e))
            note = (
                "[subagent dispatch] This command used syntax outside the host "
                "dispatcher's support (pipe / heredoc / command substitution / "
                "unknown flag), so it ran in-sandbox. If the "
                "sub-agent cannot reach the model API (404 / forbidden), retry "
                "as a standalone simple command: dra-subagent NAME --task \"...\" "
                "with only > file / >> file / 2>&1 redirects, & + wait "
                "parallelism, or && / || / ; chained checks — never pipe it or "
                "mix it with heredocs."
            )
            r["stderr"] = (r.get("stderr") or "") + "\n" + note
            return r
        return await execute_bash_async(sbx, command, timeout=timeout, envs=envs)

    # Nothing to intercept → run the ORIGINAL command as one shell. Executing
    # the parsed plan would split it on `;` / newlines / `&&` into separate
    # shells: `for …; do …; done` and `if …; then …; fi` break into syntax
    # errors, and `cd` / `export` / variables are lost between the pieces
    # (production incident: `cd temp && for u in …; do curl …; done` ran as
    # 5 independent commands).
    if not any(c["type"] == "subagent" for l in plan for c in l["cmds"]):
        return await execute_bash_async(sbx, command, timeout=timeout, envs=envs)

    buf = _Buf()
    pending: List = []

    async def drain(b: _Buf) -> int:
        if not pending:
            return 0
        tasks = pending[:]
        pending.clear()
        results = await asyncio.gather(*tasks)
        exits = []
        for (text, stderr, exit_code, side) in results:
            b.add(text, stderr, side)
            exits.append(exit_code)
        return 0 if all(e == 0 for e in exits) else next(e for e in exits if e != 0)

    async def run_cmd(cmd_obj: Dict[str, Any], b: _Buf) -> int:
        if cmd_obj["type"] == "wait":
            return await drain(b)
        if cmd_obj["type"] == "subagent":
            if depth >= config.subagent_max_depth:
                # Same refusal as the CLI (exit 3, stderr): nothing runs.
                b.add("", _CLI.depth_refusal(depth + 1, config.subagent_max_depth) + "\n", {})
                return 3
            try:
                res = await run_subagent_host(
                    sbx, cmd_obj["name"], cmd_obj["task"],
                    context=cmd_obj["context"],
                    envs=envs, overall_timeout=cmd_obj["timeout"], depth=depth,
                    read_only_dirs=read_only_dirs,
                )
            except Exception as e:
                res = {
                    "result": f"SubAgent execution error: {e}",
                    "tool_calls_count": 0, "execution_time": "",
                    "work_dir": "", "exit_code": 1,
                }
            text = redact_secrets(_format_cli_output(
                {**res, "_name": cmd_obj["name"]}, cmd_obj["output"]
            ))
            if not text.endswith("\n"):
                text += "\n"
            out_redir = cmd_obj["out_redirect"]
            if out_redir:
                try:
                    await _write_redirect(sbx, out_redir[0], text, out_redir[1], envs)
                except Exception as e:
                    logger.warning(f"Sub-agent redirect write failed: {e}")
            # side effects (files the sub-agent created) always bubble up,
            # with or without a stdout redirect.
            b.add("" if out_redir else text, "", res)
            return res.get("exit_code", 0)
        # plain
        r = await execute_bash_async(sbx, cmd_obj["raw"], timeout=timeout, envs=envs)
        b.add(r.get("stdout") or "", r.get("stderr") or "", r)
        return r.get("exit_code", 0)

    async def run_list(list_obj: Dict[str, Any]):
        b = _Buf()
        ok = True
        exit_code = 0
        for cmd_obj in list_obj["cmds"]:
            conn = cmd_obj["connector"]
            if conn == "&&" and not ok:
                continue
            if conn == "||" and ok:
                continue
            exit_code = await run_cmd(cmd_obj, b)
            ok = (exit_code == 0)
        text, stderr, side, usage = b.render()
        # Merge the list's sub-agent usage into `side` so the caller's
        # buf.add() folds it — same channel as file side effects, and it
        # keeps parallel bg lists from interleaving (each owns its buf).
        if usage["total_tokens"] > 0:
            side = {**side, "token_usage": usage}
        return text, stderr, exit_code, side

    last_fg = None
    for list_obj in plan:
        if list_obj["bg"]:
            pending.append(asyncio.create_task(run_list(list_obj)))
        else:
            text, stderr, exit_code, side = await run_list(list_obj)
            buf.add(text, stderr, side)
            last_fg = exit_code
    # Trailing background jobs: their output still reaches the caller (shell
    # semantics: without `wait` their status doesn't affect the exit code).
    await drain(buf)

    _, _, _, usage_total = buf.render()
    result: Dict[str, Any] = {
        "exit_code": last_fg if last_fg is not None else 0,
        "stdout": "".join(buf.out),
        "stderr": "".join(buf.err),
    }
    if buf.side["workspace_files"] is not None:
        result["workspace_files"] = buf.side["workspace_files"]
    if usage_total["total_tokens"] > 0:
        result["token_usage"] = usage_total
    return result
