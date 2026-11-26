"""
Background sub-agents: `dra-subagent NAME --task … --background` and
`dra-agents list|wait|result|cancel|send`.

A background sub-agent is a job of the TURN, owned by the backend: the main
agent starts it and keeps working; when it finishes, the main loop injects a
notification at its next round boundary (`take_unreported`), and a turn does
not end while one is still running (the loop waits for it instead). Stopping
the turn cancels every job (`shutdown`).

Where the sub-agent's model loop runs follows `config.subagent_mode`, exactly
as for a foreground `dra-subagent`:

* `host`    — `subagent_host.run_subagent_host` as an asyncio task (LLM on
              the backend, bash in the sandbox).
* `sandbox` — the in-sandbox CLI as an e2b BACKGROUND command (killable via
              its handle). The usual post-processing of a sandbox command is
              done here by hand: redaction, key-rotation markers, the child's
              `__DRA_USAGE__`, and a workspace scan so deliverables it wrote
              to outputs/ still become result cards (files written between
              the main agent's own commands are invisible to their scans).

`send` continues a FINISHED job from the `.session.json` both modes leave in
the sub-agent's work dir: same messages, same work dir, a fresh budget.
"""

import asyncio
import json
import re
import shlex
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from agent import subagent_trace
from agent.markers import extract_usage_markers
from core.config import config, logger
from shared.context_compaction import clip_output

_NAME_RE = re.compile(r"^[\w.-]{1,64}$")


@dataclass
class BgJob:
    name: str
    task: str
    status: str = "running"          # running | done | failed | cancelled
    started: float = field(default_factory=time.time)
    finished: Optional[float] = None
    result: str = ""
    tool_calls: int = 0
    work_dir: str = ""
    session: str = ""
    runs: int = 1                    # 1 + follow-ups (`send`)
    reported: bool = True            # completion delivered to the model?
    runner: Optional[asyncio.Task] = None
    handle: Any = None               # e2b CommandHandle (sandbox mode)
    # Where its live steps go: the trace of the tool call that started it
    # (or, after `send`, of the call that continued it). None: not traced.
    trace_link: Optional[subagent_trace.TraceLink] = None

    def tool_index(self) -> Optional[int]:
        return self.trace_link.tool_index if self.trace_link else None

    def elapsed(self) -> float:
        return (self.finished or time.time()) - self.started

    def view(self) -> Dict[str, Any]:
        """What the browser gets (`bg_agent` SSE event) — no task text."""
        return {"name": self.name, "status": self.status, "started_at": self.started,
                "finished_at": self.finished, "tool_calls": self.tool_calls,
                "runs": self.runs, "tool_index": self.tool_index()}


def _fmt_elapsed(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 60}m{sec % 60:02d}s" if sec >= 60 else f"{sec}s"


class BackgroundAgents:
    """The background sub-agents of one turn."""

    def __init__(self, ensure_sandbox: Callable, envs: Callable[[], Dict[str, str]],
                 read_only_dirs: Callable[[], Any],
                 on_usage: Callable[[Dict[str, Any]], None],
                 on_exec_result: Callable[[Dict[str, Any]], None],
                 bridge: Optional[Callable[[], Any]] = None):
        self._ensure_sandbox = ensure_sandbox
        self._envs = envs
        self._read_only_dirs = read_only_dirs
        self._on_usage = on_usage
        self._on_exec_result = on_exec_result
        # The turn's sub-agent bridge (host mode): a nested `dra-subagent` in
        # the job's own commands is served over it.
        self._bridge = bridge or (lambda: None)
        self.jobs: Dict[str, BgJob] = {}
        # `changed` wakes a `dra-agents wait` / the end-of-turn wait;
        # `ui_changed` wakes the streaming loop's event pump. Separate events,
        # because each consumer clears its own.
        self.changed = asyncio.Event()
        self.ui_changed = asyncio.Event()
        self._events: List[Dict[str, Any]] = []

    async def __aenter__(self) -> "BackgroundAgents":
        return self

    async def __aexit__(self, *exc) -> None:
        # Entered after the sandbox contexts, so this runs BEFORE they tear
        # the sandbox down: no job outlives its turn.
        await self.shutdown()

    # ── state ──────────────────────────────────────────────────────────────

    def running(self) -> List[BgJob]:
        return [j for j in self.jobs.values() if j.status == "running"]

    def has_running(self) -> bool:
        return any(j.status == "running" for j in self.jobs.values())

    def take_events(self) -> List[Dict[str, Any]]:
        ev, self._events = self._events, []
        return ev

    def take_unreported(self) -> List[BgJob]:
        """Finished jobs whose outcome the model has not seen yet (each is
        reported exactly once — by this, or by a `wait` that returned it)."""
        out = [j for j in self.jobs.values() if j.status != "running" and not j.reported]
        for j in out:
            j.reported = True
        return out

    def _touch(self, job: BgJob) -> None:
        self._events.append(job.view())
        self.changed.set()
        self.ui_changed.set()

    # ── start / send ───────────────────────────────────────────────────────

    async def start(self, name: str, task: str, context: Optional[str] = None,
                    timeout: Optional[int] = None,
                    trace_link: Optional[subagent_trace.TraceLink] = None) -> str:
        name = (name or "").strip()
        if not _NAME_RE.match(name):
            return (f"[error] invalid sub-agent name {name!r}: use letters, digits, "
                    "_ . - (max 64 chars)")
        if not (task or "").strip():
            return "[error] --task is empty"
        old = self.jobs.get(name)
        if old and old.status == "running":
            return (f"[error] a background sub-agent named {name!r} is already running "
                    f"— pick another name, or `dra-agents wait {name}`")
        if len(self.running()) >= config.bg_agents_max_running:
            return (f"[error] {config.bg_agents_max_running} background sub-agents are "
                    "already running — wait for one first (`dra-agents wait`)")
        job = BgJob(name=name, task=task, reported=False, trace_link=trace_link)
        self.jobs[name] = job
        job.runner = asyncio.ensure_future(self._run(job, task, context, timeout, None))
        self._touch(job)
        return (f"Background sub-agent '{name}' started. Keep working — you will be "
                "notified automatically when it finishes (no need to poll). "
                f"Manage it with: dra-agents list | wait {name} | cancel {name}.")

    async def send(self, name: str, message: str, timeout: Optional[int] = None,
                   trace_link: Optional[subagent_trace.TraceLink] = None) -> str:
        job = self.jobs.get(name)
        if job is None:
            return f"[error] no background sub-agent named {name!r} in this turn"
        if job.status == "running":
            return (f"[error] '{name}' is still running — wait for it "
                    f"(`dra-agents wait {name}`), then send the follow-up")
        if not job.session:
            return (f"[error] '{name}' left no session to continue from "
                    f"(status: {job.status}); start a new sub-agent instead")
        if len(self.running()) >= config.bg_agents_max_running:
            return (f"[error] {config.bg_agents_max_running} background sub-agents are "
                    "already running — wait for one first")
        job.status, job.started, job.finished = "running", time.time(), None
        job.reported, job.runs, job.result = False, job.runs + 1, ""
        if trace_link is not None:
            job.trace_link = trace_link
        job.runner = asyncio.ensure_future(self._run(job, message, None, timeout, job.session))
        self._touch(job)
        return (f"Follow-up sent: '{name}' continues in the background with its previous "
                "context and work directory. You will be notified when it finishes.")

    async def _run(self, job: BgJob, task: str, context: Optional[str],
                   timeout: Optional[int], resume: Optional[str]) -> None:
        try:
            if config.subagent_mode == "host":
                res = await self._run_host(job, task, context, timeout, resume)
            else:
                res = await self._run_sandbox(job, task, context, timeout, resume)
            if job.status == "cancelled":
                # killed by `cancel`: its handle returned a killed command —
                # that is not a result.
                job.result = job.result or "Cancelled before it finished."
                return
            job.result = str(res.get("result") or "(no result)")
            job.tool_calls = int(res.get("tool_calls_count") or 0)
            job.work_dir = res.get("work_dir") or job.work_dir
            job.session = res.get("session") or job.session
            job.status = "done" if not res.get("_failed") else "failed"
            await self._write_result_file(job)
        except asyncio.CancelledError:
            job.status = "cancelled"
            job.result = job.result or "Cancelled before it finished."
            raise
        except Exception as e:
            logger.error(f"Background sub-agent {job.name} failed: {e}")
            job.status = "failed"
            job.result = f"Background sub-agent error: {e}"
        finally:
            job.finished = time.time()
            job.handle = None
            self._touch(job)

    async def _run_host(self, job, task, context, timeout, resume) -> Dict[str, Any]:
        from agent.subagent_host import run_subagent_host  # deferred: import cycle
        sbx = await self._ensure_sandbox()
        from agent import subagent_bridge  # deferred: import cycle
        res = await subagent_trace.under(job.trace_link, lambda: subagent_bridge.using(
            self._bridge(), lambda: run_subagent_host(
                sbx, job.name, task, context=context, envs=self._envs(),
                overall_timeout=timeout, read_only_dirs=self._read_only_dirs(),
                resume_path=resume)))
        if res.get("token_usage"):
            self._on_usage(res["token_usage"])
        self._on_exec_result(res)
        return res

    async def _run_sandbox(self, job, task, context, timeout, resume) -> Dict[str, Any]:
        from e2b import CommandExitException

        from sandbox import sandbox_secrets
        from sandbox.sandbox_manager import (
            _redact_exec_result,
            observe_deliverables,
            scan_files,
        )

        sbx = await self._ensure_sandbox()
        parts = ["dra-subagent", shlex.quote(job.name), "--task", shlex.quote(task),
                 "--output", "json"]
        if context:
            parts += ["--context", shlex.quote(context)]
        if timeout:
            parts += ["--timeout", str(int(timeout))]
        if resume:
            parts += ["--resume", shlex.quote(resume)]
        cmd = " ".join(parts)

        async def run(envs: Dict[str, str]) -> Dict[str, Any]:
            job.handle = await asyncio.to_thread(
                sbx.commands.run, cmd, background=True, envs=envs,
                timeout=config.bash_timeout_subagent)
            try:
                r = await asyncio.to_thread(job.handle.wait)
                return {"exit_code": r.exit_code, "stdout": r.stdout, "stderr": r.stderr}
            except CommandExitException as e:
                return {"exit_code": e.exit_code, "stdout": e.stdout, "stderr": e.stderr}

        # Its steps stream into the starting tool call's trace while it runs.
        result = await subagent_trace.run_traced(sbx, job.trace_link, self._envs(), run)
        result = await asyncio.to_thread(_redact_exec_result, result)
        result = await sandbox_secrets.handle_key_markers(
            getattr(sbx, "sandbox_id", None), cmd, result)
        stdout, _u1 = extract_usage_markers(result.get("stdout") or "")
        stderr, _u2 = extract_usage_markers(result.get("stderr") or "")
        for u in _u1 + _u2:
            self._on_usage(u)
        # Its files reach the turn like a command's: the live tree, and the
        # deliverable uploader (which also catches what it wrote meanwhile).
        after = await scan_files(sbx)
        observe_deliverables(sbx, after)
        self._on_exec_result({"workspace_files": after})
        try:
            start, end = stdout.index("{"), stdout.rindex("}") + 1
            res = json.loads(stdout[start:end])
            if not isinstance(res, dict):
                raise ValueError
        except ValueError:
            res = {"result": (stdout or stderr or "(no output)")[-20000:], "_failed": True}
        if result.get("exit_code") not in (0, None):
            res["_failed"] = True
            if stderr:
                res["result"] = f"{res.get('result', '')}\n\n[stderr]\n{stderr[-4000:]}"
        return res

    async def _write_result_file(self, job: BgJob) -> None:
        """The full result next to the sub-agent's files, for `sed`/`grep`."""
        if not job.work_dir:
            return
        try:
            sbx = await self._ensure_sandbox()
            await asyncio.to_thread(sbx.files.write, f"{job.work_dir}/result.md", job.result)
        except Exception as e:
            logger.warning(f"background result write failed ({job.name}): {e}")

    # ── cancel / shutdown ──────────────────────────────────────────────────

    async def cancel(self, name: str) -> str:
        job = self.jobs.get(name)
        if job is None:
            return f"[error] no background sub-agent named {name!r}"
        if job.status != "running":
            return f"'{name}' is not running (status: {job.status})"
        job.status = "cancelled"
        job.reported = True   # the model asked for it; no notification needed
        await self._stop(job)
        return f"Cancelled '{name}'."

    async def _stop(self, job: BgJob) -> None:
        if job.handle is not None:
            try:
                await asyncio.to_thread(job.handle.kill)
            except Exception:
                pass
        if job.runner and not job.runner.done():
            job.runner.cancel()
            await asyncio.wait({job.runner}, timeout=5)

    async def shutdown(self) -> None:
        """The turn is over (finished, stopped or failed): stop every job."""
        for job in self.running():
            job.status = "cancelled"
            try:
                await self._stop(job)
            except Exception as e:
                logger.warning(f"background sub-agent {job.name} stop failed: {e}")

    # ── reports to the model ───────────────────────────────────────────────

    def list_text(self) -> str:
        if not self.jobs:
            return "No background sub-agents in this turn."
        rows = []
        for j in self.jobs.values():
            extra = f", {j.tool_calls} tool calls" if j.status != "running" else ""
            rows.append(f"- {j.name}: {j.status} ({_fmt_elapsed(j.elapsed())}{extra})"
                        + (f" — work dir {j.work_dir}" if j.work_dir else ""))
        return "Background sub-agents:\n" + "\n".join(rows)

    def result_text(self, name: str) -> str:
        job = self.jobs.get(name)
        if job is None:
            return f"[error] no background sub-agent named {name!r}"
        if job.status == "running":
            return f"'{name}' is still running ({_fmt_elapsed(job.elapsed())})."
        job.reported = True
        return self.report(job, limit=config.subagent_result_max_length)

    def report(self, job: BgJob, limit: Optional[int] = None) -> str:
        """One finished job, as the model reads it."""
        head = {"done": "finished", "failed": "FAILED",
                "cancelled": "was cancelled"}.get(job.status, job.status)
        lines = [f"Background sub-agent '{job.name}' {head} "
                 f"({_fmt_elapsed(job.elapsed())}, {job.tool_calls} tool calls)."]
        if job.work_dir:
            lines.append(f"Work directory: {job.work_dir}")
            lines.append(f"Full result: {job.work_dir}/result.md")
        if job.session and job.status in ("done", "failed"):
            lines.append(f'Follow up with: dra-agents send {job.name} "…" '
                         "(it continues with its whole previous context)")
        lines.append("--- result ---")
        lines.append(clip_output(job.result, limit or config.bg_agent_notice_max_chars))
        return "\n".join(lines)

    def notification(self, jobs: List[BgJob]) -> str:
        still = [j.name for j in self.running()]
        body = "\n\n".join(self.report(j) for j in jobs)
        tail = (f"\n\nStill running in the background: {', '.join(still)}." if still
                else "\n\nNo background sub-agents are running now.")
        return "[后台子代理通知 — background sub-agent update]\n" + body + tail

    async def wait(self, names: List[str], wait_all: bool, timeout: Optional[int],
                   interrupt: Optional[asyncio.Event] = None) -> str:
        unknown = [n for n in names if n not in self.jobs]
        if unknown:
            return f"[error] no background sub-agent named {', '.join(unknown)}"
        targets = names or list(self.jobs)
        if not targets:
            return "No background sub-agents in this turn."
        limit = min(int(timeout or config.bg_agents_wait_default),
                    config.bg_agents_wait_max)
        deadline = time.time() + limit
        interrupted = False

        def ready() -> bool:
            js = [self.jobs[n] for n in targets]
            if wait_all:
                return all(j.status != "running" for j in js)
            return any(j.status != "running" and not j.reported for j in js) \
                or all(j.status != "running" for j in js)

        while not ready():
            left = deadline - time.time()
            if left <= 0:
                break
            if interrupt is not None and interrupt.is_set():
                interrupted = True
                break
            self.changed.clear()
            waiters = [asyncio.ensure_future(self.changed.wait())]
            if interrupt is not None:
                waiters.append(asyncio.ensure_future(interrupt.wait()))
            try:
                await asyncio.wait(waiters, timeout=left,
                                   return_when=asyncio.FIRST_COMPLETED)
            finally:
                for w in waiters:
                    w.cancel()

        finished = [self.jobs[n] for n in targets
                    if self.jobs[n].status != "running" and not self.jobs[n].reported]
        for j in finished:
            j.reported = True
        parts = [self.report(j) for j in finished]
        running = [n for n in targets if self.jobs[n].status == "running"]
        if interrupted:
            parts.append("[wait returned early: the user sent you a message — it is "
                         "delivered right after this tool call]")
        elif running and not finished:
            parts.append(f"[wait timed out after {limit}s]")
        if running:
            parts.append(f"Still running: {', '.join(running)}.")
        if not parts:
            parts.append("Nothing new: every targeted sub-agent had already been reported.")
        return "\n\n".join(parts)
