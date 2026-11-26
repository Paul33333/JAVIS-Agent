"""
Live sub-agent trajectories: what a sub-agent is doing, step by step, while
it runs — shown to the user like the main agent's own steps.

Where the events come from
--------------------------
Every sub-agent loop reports the same five kinds of event:

    start   {name, task, parent, parent_call, resumed}
    text    {round, text}                  what the model wrote this round
    tool    {call, tool, command}          a tool call starts
    result  {call, exit_code, stdout, stderr, duration}
    end     {status, tool_calls, elapsed, result}

plus `agent` (its id), `seq` (per agent, from 0) and `ts` (epoch seconds).

* `sandbox` sub-agent mode — the in-sandbox CLI (`cli_tools/dra_subagent.py`)
  appends them as JSON lines to `$DRA_TRACE_FILE`. A nested sub-agent inherits
  the file and is told its parent through `DRA_TRACE_PARENT` /
  `DRA_TRACE_CALL`. A file, not stderr: a nested sub-agent's stderr is
  captured by its parent, and the main agent often redirects `2>&1` or
  `> file`. The host follows the file with a background `tail -F` while the
  command runs (`run_traced`), then reads it once more in full when the
  command ends, so a slow tail never loses an event.
* `host` sub-agent mode — `subagent_host.run_subagent_host` emits the same
  events directly (`AgentTracer`).

Which main-agent tool call a sub-agent belongs to rides a context variable
(`_LINK`), set by `AgentLoop._dispatch` around each command and, inside a
host-mode sub-agent, around each of ITS commands (that is how a nested
sub-agent finds its parent). Background sub-agents keep the link of the tool
call that started (or `send`-continued) them.

Everything here is untrusted sandbox output: `normalize` validates the shape,
clips every string and runs it through the secret redactor before an event is
kept, streamed (`subagent_trace` SSE event) or stored (`subagent_traces`
table, fetched on demand by the panel — never inside the message segments).
"""

import asyncio
import contextvars
import json
import re
import time
import uuid
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set

from agent.markers import tool_description
from core.config import logger, redact_secrets

TRACE_DIR = "/tmp/dra_trace"

# Per-field caps. The in-sandbox CLI clips with the same numbers before
# writing (drift-guarded by tests); these are the authority.
TASK_MAX = 2000
TEXT_MAX = 4000
COMMAND_MAX = 4000
STDOUT_MAX = 3000
STDERR_MAX = 1500
RESULT_MAX = 8000

# Per main-agent tool call. Past MAX_CHARS the big fields of later events are
# cut short (the steps stay visible, their outputs do not); past MAX_EVENTS
# only start / end events are kept.
MAX_EVENTS = 5000
MAX_CHARS = 3_000_000
LEAN_MAX = 300

KINDS = ("start", "text", "tool", "result", "end")
END_STATUSES = ("done", "error", "timeout", "limit", "stopped", "cancelled")
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def clip(text: Any, limit: int) -> str:
    """Head + tail of `text` within `limit` chars (same rule as the CLI's
    `trace_clip`): the end of a command's output is usually what matters."""
    s = text if isinstance(text, str) else ("" if text is None else str(text))
    if len(s) <= limit:
        return s
    note = f"\n…[{len(s) - limit} chars omitted]…\n"
    keep = max(0, limit - len(note))
    head = keep * 2 // 3
    return s[:head] + note + s[len(s) - (keep - head):]


def _str(raw: dict, key: str, limit: int) -> str:
    return redact_secrets(clip(raw.get(key), limit))


def _id(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and _ID_RE.match(value) else None


def _int(value: Any, default: int = 0) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def _num(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return float(value)


def normalize(raw: Any, lean: bool = False) -> Optional[Dict[str, Any]]:
    """A validated, clipped, redacted copy of one event — or None."""
    if not isinstance(raw, dict):
        return None
    agent = _id(raw.get("agent"))
    kind = raw.get("kind")
    seq = raw.get("seq")
    if not agent or kind not in KINDS or not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
        return None
    ev: Dict[str, Any] = {"agent": agent, "seq": seq, "kind": kind,
                          "ts": round(_num(raw.get("ts"), time.time()), 3)}
    big = (lambda n: min(n, LEAN_MAX)) if lean else (lambda n: n)
    if kind == "start":
        ev["name"] = redact_secrets(clip(raw.get("name") or "sub-agent", 80))
        ev["task"] = _str(raw, "task", TASK_MAX)
        ev["parent"] = _id(raw.get("parent"))
        pc = raw.get("parent_call")
        ev["parent_call"] = clip(pc, 128) if isinstance(pc, str) and pc else None
        ev["resumed"] = bool(raw.get("resumed"))
    elif kind == "text":
        ev["round"] = _int(raw.get("round"))
        ev["text"] = _str(raw, "text", big(TEXT_MAX))
    elif kind == "tool":
        ev["call"] = clip(raw.get("call") or "", 128)
        ev["tool"] = clip(raw.get("tool") or "execute_bash", 32)
        ev["command"] = _str(raw, "command", big(COMMAND_MAX))
        # The model's label for the step (execute_bash's `description`):
        # one line, redacted, DESCRIPTION_MAX chars — absent when it gave none.
        desc = tool_description(raw.get("description"))
        if desc:
            ev["description"] = desc
    elif kind == "result":
        ev["call"] = clip(raw.get("call") or "", 128)
        ev["exit_code"] = _int(raw.get("exit_code"), -1)
        ev["stdout"] = _str(raw, "stdout", big(STDOUT_MAX))
        ev["stderr"] = _str(raw, "stderr", big(STDERR_MAX))
        ev["duration"] = round(_num(raw.get("duration")), 2)
    else:  # end
        status = raw.get("status")
        ev["status"] = status if status in END_STATUSES else "done"
        ev["tool_calls"] = _int(raw.get("tool_calls"))
        ev["elapsed"] = round(_num(raw.get("elapsed")), 1)
        ev["result"] = _str(raw, "result", big(RESULT_MAX))
    return ev


class Trace:
    """The sub-agents started by ONE main-agent tool call (several when the
    command runs them in parallel, plus whatever they nest)."""

    def __init__(self, hub: "TraceHub", tool_index: int):
        self.hub = hub
        self.tool_index = tool_index
        self.id = uuid.uuid4().hex
        self.events: List[Dict[str, Any]] = []
        self._seen: Set[tuple] = set()
        self._chars = 0
        # agent id → {name, parent, status, tool_calls, started, ended}
        self.agents: Dict[str, Dict[str, Any]] = {}

    def add(self, raw: Any) -> bool:
        key = (raw.get("agent"), raw.get("seq")) if isinstance(raw, dict) else None
        if key is None or key in self._seen:
            return False
        ev = normalize(raw, lean=self._chars > MAX_CHARS)
        if ev is None:
            return False
        if len(self.events) >= MAX_EVENTS and ev["kind"] not in ("start", "end"):
            return False
        self._seen.add(key)
        self._chars += len(json.dumps(ev, ensure_ascii=False))
        self.events.append(ev)
        self._fold(ev)
        self.hub._queue(self, ev)
        return True

    def add_line(self, line: str) -> bool:
        line = line.strip()
        if not line.startswith("{"):
            return False
        try:
            return self.add(json.loads(line))
        except ValueError:
            return False

    def _fold(self, ev: Dict[str, Any]) -> None:
        a = self.agents.setdefault(ev["agent"], {
            "name": "sub-agent", "parent": None, "status": "running",
            "tool_calls": 0, "started": ev["ts"], "ended": None})
        if ev["kind"] == "start":
            a.update(name=ev["name"], parent=ev["parent"], started=ev["ts"])
        elif ev["kind"] == "tool":
            a["tool_calls"] += 1
        elif ev["kind"] == "end":
            a.update(status=ev["status"], ended=ev["ts"])
            a["tool_calls"] = max(a["tool_calls"], ev["tool_calls"])

    def running(self) -> bool:
        return any(a["status"] == "running" for a in self.agents.values())

    def close_open(self, agents: Optional[Set[str]] = None, status: str = "stopped") -> None:
        """Agents that never reported their end (killed at a timeout, the
        command cut off) are over once their command is: say so, rather than
        leaving the UI spinning."""
        now = time.time()
        for aid, a in list(self.agents.items()):
            if a["status"] != "running" or (agents is not None and aid not in agents):
                continue
            seq = 1 + max((e["seq"] for e in self.events if e["agent"] == aid), default=-1)
            self.add({"agent": aid, "seq": seq, "kind": "end", "ts": now, "status": status,
                      "tool_calls": a["tool_calls"], "elapsed": now - a["started"], "result": ""})

    def summary(self) -> List[Dict[str, Any]]:
        """Its top-level sub-agents, for the feed row (no fetch needed)."""
        out = []
        for aid, a in self.agents.items():
            if a["parent"] and a["parent"] in self.agents:
                continue
            out.append({"id": aid, "name": a["name"], "status": a["status"],
                        "tool_calls": a["tool_calls"],
                        "elapsed": round((a["ended"] or time.time()) - a["started"], 1)})
        return out


@dataclass(frozen=True)
class TraceLink:
    """Where a sub-agent started in the current context reports: the main
    tool call's trace, and (nested) which agent + tool call started it."""
    hub: "TraceHub"
    tool_index: int
    parent: Optional[str] = None
    parent_call: Optional[str] = None

    @property
    def trace(self) -> Trace:
        return self.hub.trace_for(self.tool_index)

    def child(self, parent: str, parent_call: Optional[str]) -> "TraceLink":
        return TraceLink(self.hub, self.tool_index, parent, parent_call)

    def env(self) -> Dict[str, str]:
        out = {}
        if self.parent:
            out["DRA_TRACE_PARENT"] = self.parent
        if self.parent_call:
            out["DRA_TRACE_CALL"] = self.parent_call
        return out


_LINK: contextvars.ContextVar[Optional[TraceLink]] = contextvars.ContextVar(
    "dra_subagent_trace", default=None)


def current() -> Optional[TraceLink]:
    return _LINK.get()


async def under(link: Optional[TraceLink], factory: Callable[[], Awaitable[Any]]) -> Any:
    """Run `factory()` with `link` as the current trace link. Await this (or
    wrap it in a task) — the link is set inside, so a task created from it
    sees it too."""
    token = _LINK.set(link)
    try:
        return await factory()
    finally:
        _LINK.reset(token)


class TraceHub:
    """One turn's sub-agent traces. Disabled (every link None) unless the
    streaming loop turns it on — nobody watches a non-streaming run."""

    def __init__(self) -> None:
        self.enabled = False
        self.changed = asyncio.Event()
        self._traces: Dict[int, Trace] = {}
        self._pending: Dict[str, List[Dict[str, Any]]] = {}

    def link(self, tool_index: Optional[int]) -> Optional[TraceLink]:
        if not self.enabled or tool_index is None:
            return None
        return TraceLink(self, tool_index)

    def trace_for(self, tool_index: int) -> Trace:
        t = self._traces.get(tool_index)
        if t is None:
            t = self._traces[tool_index] = Trace(self, tool_index)
        return t

    def traces(self) -> List[Trace]:
        return [t for t in self._traces.values() if t.events]

    def _queue(self, trace: Trace, ev: Dict[str, Any]) -> None:
        self._pending.setdefault(trace.id, []).append(ev)
        self.changed.set()

    def has_pending(self) -> bool:
        return bool(self._pending)

    def take_events(self) -> List[Dict[str, Any]]:
        """New events since the last call, one payload per trace."""
        if not self._pending:
            return []
        by_id = {t.id: t for t in self._traces.values()}
        out = []
        for tid, evs in self._pending.items():
            t = by_id.get(tid)
            if t is not None:
                out.append({"trace_id": tid, "tool_index": t.tool_index, "events": evs})
        self._pending = {}
        return out

    def close_all(self) -> None:
        for t in self._traces.values():
            t.close_open()

    async def persist(self, conversation_id: Optional[str]) -> None:
        """Store every non-empty trace (the panel fetches it after a reload).
        Never fails the turn."""
        if not conversation_id:
            return
        from core import db  # deferred: keep this module importable without the DB
        for t in self.traces():
            try:
                await db.save_subagent_trace(t.id, conversation_id, t.tool_index, t.events)
            except Exception as e:
                logger.warning(f"subagent trace save failed ({t.id}): {e}")

    def annotate(self, segments: List[dict]) -> None:
        """Put each trace's id + summary on its tool_call segment."""
        by_index = {t.tool_index: t for t in self.traces()}
        if not by_index:
            return
        for seg in segments:
            if seg.get("type") == "tool_call" and seg.get("toolIndex") in by_index:
                t = by_index[seg["toolIndex"]]
                seg["traceId"] = t.id
                seg["subagents"] = t.summary()


class AgentTracer:
    """A host-side sub-agent's own events (host sub-agent mode). A no-op
    when there is no link."""

    def __init__(self, link: Optional[TraceLink], name: str, task: str, resumed: bool = False):
        self.link = link
        self.id = uuid.uuid4().hex[:12]
        self.seq = 0
        self.started = time.time()
        self.ended = False
        self.tool_calls = 0
        self.emit("start", name=name, task=task, resumed=resumed,
                  parent=link.parent if link else None,
                  parent_call=link.parent_call if link else None)

    # Same helpers as the CLI's `_Tracer`, so both loops read alike. Pure
    # observation by the harness — the model never sees any of it — so none
    # of them may raise into the sub-agent's loop.
    def text(self, round_no: int, text: Optional[str]) -> None:
        try:
            if text and text.strip():
                self.emit("text", round=round_no, text=text)
        except Exception:
            pass

    def tool(self, call_id: str, tool: str, command: str, description: Any = None) -> None:
        self.tool_calls += 1
        # normalize() cleans the description (or drops it).
        self.emit("tool", call=call_id, tool=tool, command=command, description=description)

    def result(self, call_id: str, res: Dict[str, Any], duration: float) -> None:
        try:
            self.emit("result", call=call_id, exit_code=res.get("exit_code", -1),
                      stdout=res.get("stdout") or "", stderr=res.get("stderr") or "",
                      duration=duration)
        except Exception:
            pass

    def emit(self, kind: str, **fields: Any) -> None:
        if self.link is None:
            return
        ev = {"agent": self.id, "seq": self.seq, "ts": time.time(), "kind": kind, **fields}
        self.seq += 1
        try:
            self.link.trace.add(ev)
        except Exception as e:  # cosmetic — never break the sub-agent
            logger.warning(f"subagent trace emit failed: {e}")

    def end(self, status: str, tool_calls: int, result: str) -> None:
        if self.ended:
            return
        self.ended = True
        self.emit("end", status=status, tool_calls=tool_calls,
                  elapsed=time.time() - self.started, result=result)

    def child(self, call_id: Optional[str]) -> Optional[TraceLink]:
        return self.link.child(self.id, call_id) if self.link else None


# ---------------------------------------------------------------------------
# Sandbox side: follow $DRA_TRACE_FILE while a command runs
# ---------------------------------------------------------------------------

def _wait_handle(handle, on_stdout) -> None:
    try:
        handle.wait(on_stdout=on_stdout)
    except Exception:
        pass  # killed (non-zero exit) or the stream dropped — both are the end


async def run_traced(sbx, link: Optional[TraceLink], envs: Optional[Dict[str, str]],
                     run: Callable[[Optional[Dict[str, str]]], Awaitable[Any]]) -> Any:
    """`await run(envs)` with the sub-agents it starts reporting into `link`'s
    trace. Without a link this is just `run(envs)`.

    The CLI appends to a per-command file; a background `tail -F` streams it
    while the command runs. Afterwards the file is read once in full (events
    are deduplicated by agent + seq), so the stored trace is complete however
    far the tail lagged — or if it never started.
    """
    if link is None:
        return await run(envs)
    trace = link.trace
    path = f"{TRACE_DIR}/{uuid.uuid4().hex}.jsonl"
    run_envs = {**(envs or {}), "DRA_TRACE_FILE": path, **link.env()}
    loop = asyncio.get_running_loop()
    seen_agents: Set[str] = set()

    def ingest(lines: List[str]) -> None:
        for line in lines:
            if trace.add_line(line):
                try:
                    seen_agents.add(trace.events[-1]["agent"])
                except IndexError:
                    pass

    partial = {"s": ""}

    def on_stdout(chunk: str) -> None:  # e2b worker thread
        partial["s"] += chunk
        *lines, partial["s"] = partial["s"].split("\n")
        if lines:
            loop.call_soon_threadsafe(ingest, lines)

    handle = waiter = None
    try:
        handle = await asyncio.to_thread(
            sbx.commands.run,
            f"mkdir -p {TRACE_DIR} && touch {path} && exec tail -n +1 -F {path} 2>/dev/null",
            background=True, timeout=0)
        waiter = asyncio.ensure_future(asyncio.to_thread(_wait_handle, handle, on_stdout))
    except Exception as e:
        logger.warning(f"subagent trace tail did not start: {e}")
    try:
        return await run(run_envs)
    finally:
        if handle is not None:
            try:
                await asyncio.to_thread(handle.kill)
            except Exception:
                pass
        if waiter is not None:
            await asyncio.wait({waiter}, timeout=5)
        try:
            raw = await asyncio.to_thread(sbx.files.read, path)
            ingest(raw.splitlines() if isinstance(raw, str) else [])
        except Exception:
            pass
        # Only the agents of THIS file: two background jobs started by one
        # tool call share a trace, and one ending must not close the other.
        trace.close_open(seen_agents)
        try:
            await asyncio.to_thread(sbx.files.remove, path)
        except Exception:
            pass
