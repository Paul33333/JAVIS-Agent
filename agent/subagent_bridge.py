"""
Host sub-agent bridge (`host` sub-agent mode, `config.subagent_bridge`).

Why
---
In host mode the model is reachable from the backend only, so a sub-agent's
model loop must run here. It used to be done by PARSING the main agent's bash
command and intercepting `dra-subagent` (subagent_host.parse_command): every
form the parser did not understand — `| tail`, `--task "$(cat f)"`, an empty
`""`, a script that calls the tool, `timeout N dra-subagent …` — fell back to
the sandbox, where the model is unreachable: about one sub-agent call in eight
failed with a 404 (a deployment's log, 2026-07 → 11), and the host-mode prompt carried a
strict command-form rule to limit the damage.

How
---
The command now runs in the sandbox AS WRITTEN. The backend gives each command
a token (`DRA_BRIDGE_TOKEN`); `dra-subagent` seeing it does not call the model
but drops a request into BRIDGE_DIR/req/ and waits. One watcher process per
turn (cli_tools/dra_bridge_watch.py, a background e2b command) reports new
requests on stdout; the backend runs `run_subagent_host` for each and writes
the answer to BRIDGE_DIR/res/, which `dra-subagent` prints — an ordinary
command for bash: redirects, pipes, exit codes, `&` + `wait` all behave as in
`sandbox` mode.

Lifecycle
---------
* A request is accepted only with the token of a command running NOW; the
  token says who asked (its nesting level, trace link, envs) — the level the
  request claims is not trusted.
* The command that owns a token ends (done, timed out, killed): its requests
  still running are cancelled, and answered "cancelled" so a `dra-subagent`
  still waiting (an e2b timeout only drops the connection) exits.
* `dra-subagent` killed politely writes BRIDGE_DIR/cancel/<id>; the watcher
  reports it and the request is cancelled at once.
* While requests are served the backend refreshes BRIDGE_DIR/hb every
  HEARTBEAT_SECONDS; a waiting `dra-subagent` gives up when it goes stale (the
  backend restarted). No ack within its ACK timeout: nobody is listening.
* The watcher's connection drops: it is restarted, and on start it reports
  every pending request again (deduplicated by id).
* The turn ends: everything is cancelled and the watcher killed — before the
  sandbox goes (AgentLoop enters this context after the sandbox's).
"""

import asyncio
import contextvars
import json
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set

from agent import subagent_trace
from agent.markers import fold_usage
from core.config import config, logger, redact_secrets

BRIDGE_DIR = "/tmp/dra_bridge"
WATCHER_PATH = "/tmp/cli_tools/dra_bridge_watch.py"
HEARTBEAT_SECONDS = 10
# The CLI's side of the protocol (cli_tools/dra_subagent.py, drift-guarded).
ACK_TIMEOUT = 30
HEARTBEAT_STALE = 45

_ID_RE = re.compile(r"^[0-9a-f]{8,64}$")
NAME_MAX = 200
TASK_MAX = 200_000

_BRIDGE: contextvars.ContextVar[Optional["SubagentBridge"]] = contextvars.ContextVar(
    "dra_subagent_bridge", default=None)


def current() -> Optional["SubagentBridge"]:
    return _BRIDGE.get()


async def using(bridge: Optional["SubagentBridge"], factory: Callable[[], Awaitable[Any]]) -> Any:
    """Run `factory()` with `bridge` as the current one (None: none)."""
    token = _BRIDGE.set(bridge if bridge is not None and bridge.active else None)
    try:
        return await factory()
    finally:
        _BRIDGE.reset(token)


def _new_usage() -> Dict[str, int]:
    return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
            "cached_tokens": 0, "image_tokens": 0}


@dataclass
class _Owner:
    """A command running now, and what a sub-agent it asks for inherits."""
    token: str
    level: int                         # nesting level of whoever runs the command
    envs: Optional[Dict[str, str]]
    read_only_dirs: Any
    link: Optional[subagent_trace.TraceLink]
    tasks: Dict[str, asyncio.Task] = field(default_factory=dict)
    usage: Dict[str, int] = field(default_factory=_new_usage)


class SubagentBridge:
    """The bridge of one turn (one sandbox)."""

    def __init__(self, active: Optional[bool] = None):
        self.active = (config.subagent_mode == "host" and config.subagent_bridge
                       if active is None else active)
        self._owners: Dict[str, _Owner] = {}
        self._requests: Dict[str, asyncio.Task] = {}
        self._seen: Set[str] = set()
        self._closed = False
        self._sbx = None
        self._watch_task: Optional[asyncio.Task] = None
        self._watch_lock = asyncio.Lock()
        self._handle = None
        self._hb_task: Optional[asyncio.Task] = None

    async def __aenter__(self) -> "SubagentBridge":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.shutdown()

    # ── commands ───────────────────────────────────────────────────────────

    async def run_command(self, sbx, command: str, timeout: int,
                          envs: Optional[Dict[str, str]], level: int,
                          read_only_dirs=(), link: Optional[subagent_trace.TraceLink] = None,
                          run: Optional[Callable[..., Awaitable[Dict[str, Any]]]] = None) -> Dict[str, Any]:
        """Run `command` in the sandbox with a token; serve the sub-agents it
        asks for. `level`: the nesting level of whoever runs it (0 = the main
        agent). Return shape == execute_bash_async (+ `token_usage` of the
        sub-agents it ran)."""
        if run is None:
            from sandbox.sandbox_manager import (
                execute_bash_async as run,  # deferred: import cycle
            )
        await self._ensure_watcher(sbx)
        owner = _Owner(token=uuid.uuid4().hex, level=level, envs=envs,
                       read_only_dirs=read_only_dirs, link=link)
        self._owners[owner.token] = owner
        try:
            r = await run(sbx, command, timeout=timeout,
                          envs={**(envs or {}), "DRA_BRIDGE_TOKEN": owner.token})
        finally:
            del self._owners[owner.token]
            # Whatever it started and did not wait for (killed, timed out).
            await self._cancel(list(owner.tasks.values()), answer=True)
        if owner.usage["total_tokens"] > 0:
            r = dict(r)
            if r.get("token_usage"):
                fold_usage(owner.usage, r["token_usage"])
            r["token_usage"] = owner.usage
        return r

    # ── the watcher ────────────────────────────────────────────────────────

    async def _ensure_watcher(self, sbx) -> None:
        if self._closed or (self._watch_task is not None and not self._watch_task.done()):
            return
        async with self._watch_lock:
            if self._watch_task is not None and not self._watch_task.done():
                return
            self._sbx = sbx
            started = asyncio.Event()
            self._watch_task = asyncio.ensure_future(self._watch_loop(sbx, started))
            # The first request must find it listening (a request made before
            # it starts is still reported — on start it reports all pending).
            waiter = asyncio.ensure_future(started.wait())
            await asyncio.wait({waiter, self._watch_task}, timeout=15,
                               return_when=asyncio.FIRST_COMPLETED)
            waiter.cancel()

    async def _watch_loop(self, sbx, started: asyncio.Event) -> None:
        loop = asyncio.get_running_loop()
        backoff = 1.0
        while not self._closed:
            partial = {"s": ""}

            def on_stdout(chunk: str) -> None:  # e2b worker thread
                partial["s"] += chunk
                *lines, partial["s"] = partial["s"].split("\n")
                if lines:
                    loop.call_soon_threadsafe(self._on_lines, lines)

            began = time.time()
            try:
                self._handle = await asyncio.to_thread(
                    sbx.commands.run, f"python3 {WATCHER_PATH} {BRIDGE_DIR}",
                    background=True, timeout=0)
                started.set()
                await asyncio.to_thread(subagent_trace._wait_handle, self._handle, on_stdout)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"sub-agent bridge watcher failed: {e}")
            finally:
                started.set()
            if self._closed:
                return
            logger.warning("sub-agent bridge watcher stopped — restarting")
            if time.time() - began > 60:
                backoff = 1.0
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 10.0)

    def _on_lines(self, lines: List[str]) -> None:
        for line in lines:
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            if isinstance(msg.get("req"), dict):
                self._accept(msg["req"])
            elif isinstance(msg.get("cancel"), str):
                t = self._requests.get(msg["cancel"])
                if t is not None:
                    t.cancel()
            elif isinstance(msg.get("bad"), str) and _ID_RE.match(msg["bad"]):
                rid = msg["bad"]
                if rid not in self._seen:
                    self._seen.add(rid)
                    self._spawn(rid, self._answer(rid, 2, "", f"dra-subagent: {msg.get('error') or 'bad request'}"))

    # ── requests ───────────────────────────────────────────────────────────

    def _spawn(self, rid: str, coro, owner: Optional[_Owner] = None) -> asyncio.Task:
        task = asyncio.ensure_future(coro)
        self._requests[rid] = task
        if owner is not None:
            owner.tasks[rid] = task

        def done(_t, rid=rid, owner=owner):
            self._requests.pop(rid, None)
            if owner is not None:
                owner.tasks.pop(rid, None)
        task.add_done_callback(done)
        return task

    def _accept(self, req: Dict[str, Any]) -> None:
        rid = req.get("id")
        if not isinstance(rid, str) or not _ID_RE.match(rid) or rid in self._seen or self._closed:
            return
        self._seen.add(rid)
        owner = self._owners.get(req.get("token")) if isinstance(req.get("token"), str) else None
        if owner is None:
            # Forged, or left behind by a command that is over.
            self._spawn(rid, self._answer(rid, 2, "", (
                "dra-subagent: this request does not belong to a command that is running now "
                "— run dra-subagent as part of your own command.")))
            return
        self._spawn(rid, self._serve(rid, req, owner), owner)

    async def _serve(self, rid: str, req: Dict[str, Any], owner: _Owner) -> None:
        name, task = req.get("name"), req.get("task")
        context, output, timeout = req.get("context"), req.get("output"), req.get("timeout")
        if (not isinstance(name, str) or not name.strip() or len(name) > NAME_MAX
                or not isinstance(task, str) or not task.strip() or len(task) > TASK_MAX):
            await self._answer(rid, 2, "", "dra-subagent: a name and a non-empty --task are required")
            return
        context = context if isinstance(context, str) and context else None
        output = output if output in ("text", "json") else "text"
        timeout = timeout if isinstance(timeout, int) and not isinstance(timeout, bool) and timeout > 0 else None
        if owner.level >= config.subagent_max_depth:
            from agent.subagent_host import _CLI  # deferred: import cycle
            await self._answer(rid, 3, "", _CLI.depth_refusal(owner.level + 1, config.subagent_max_depth))
            return
        await self._beat()
        await self._write(f"ack/{rid}", "1")
        self._ensure_heartbeat()
        from agent.subagent_host import (  # deferred: cycle
            _format_cli_output,
            run_subagent_host,
        )
        try:
            res = await subagent_trace.under(owner.link, lambda: using(self, lambda: run_subagent_host(
                self._sbx, name, task, context=context, envs=owner.envs,
                overall_timeout=timeout, depth=owner.level,
                read_only_dirs=owner.read_only_dirs)))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"bridged sub-agent {name} failed: {e}")
            res = {"result": f"SubAgent execution error: {e}", "tool_calls_count": 0,
                   "execution_time": "", "work_dir": "", "exit_code": 1}
        if res.get("token_usage"):
            fold_usage(owner.usage, res["token_usage"])
        text = redact_secrets(_format_cli_output({**res, "_name": name}, output))
        if not text.endswith("\n"):
            text += "\n"
        await self._answer(rid, int(res.get("exit_code") or 0), text, "")

    async def _answer(self, rid: str, exit_code: int, stdout: str, stderr: str) -> None:
        """The answer first, then the `.done` flag the CLI waits for."""
        try:
            await self._write(f"res/{rid}.json", json.dumps(
                {"exit_code": exit_code, "stdout": stdout, "stderr": stderr}, ensure_ascii=False))
            await self._write(f"res/{rid}.done", "")
        except Exception as e:
            logger.warning(f"sub-agent bridge answer {rid} not written: {e}")

    async def _write(self, rel: str, data: str) -> None:
        await asyncio.to_thread(self._sbx.files.write, f"{BRIDGE_DIR}/{rel}", data)

    # ── heartbeat ──────────────────────────────────────────────────────────

    async def _beat(self) -> None:
        try:
            await self._write("hb", f"{time.time():.0f}")
        except Exception as e:
            logger.warning(f"sub-agent bridge heartbeat failed: {e}")

    def _ensure_heartbeat(self) -> None:
        if self._hb_task is None or self._hb_task.done():
            self._hb_task = asyncio.ensure_future(self._heartbeat())

    async def _heartbeat(self) -> None:
        while not self._closed and self._requests:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            if self._requests:
                await self._beat()

    # ── cancel / shutdown ──────────────────────────────────────────────────

    async def _cancel(self, tasks: List[asyncio.Task], answer: bool) -> None:
        live = [t for t in tasks if not t.done()]
        if not live:
            return
        rids = [rid for rid, t in self._requests.items() if t in live]
        for t in live:
            t.cancel()
        await asyncio.wait(live, timeout=10)
        if answer and not self._closed:
            for rid in rids:
                await self._answer(rid, 130, "", "dra-subagent: cancelled — the command that started it ended.")

    async def shutdown(self) -> None:
        """The turn is over: stop every sub-agent and the watcher."""
        self._closed = True
        await self._cancel(list(self._requests.values()), answer=False)
        for t in (self._hb_task,):
            if t is not None and not t.done():
                t.cancel()
        if self._handle is not None:
            try:
                await asyncio.to_thread(self._handle.kill)
            except Exception:
                pass
        if self._watch_task is not None and not self._watch_task.done():
            self._watch_task.cancel()
            await asyncio.wait({self._watch_task}, timeout=5)
