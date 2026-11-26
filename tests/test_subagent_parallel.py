"""Parallel tool calls inside sub-agents: the host loop (subagent_host,
`host` mode) and the in-sandbox CLI (`sandbox` mode) run a round's
consecutive execute_bash calls at once, edit_file stays a barrier, and the
tool messages keep call order."""

import asyncio
import importlib.util
import json
import os
import sys
import threading
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent import agent_loop, subagent_host

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _tc(cid, name, args):
    tc = MagicMock()
    tc.id, tc.type = cid, "function"
    tc.function.name, tc.function.arguments = name, json.dumps(args)
    return tc


BASH3 = [("execute_bash", {"command": c}) for c in ("cmd-a", "cmd-b", "cmd-c")]
BARRIER = [("execute_bash", {"command": "before"}),
           ("edit_file", {"action": "create", "path": "x.md", "file_text": "x"}),
           ("execute_bash", {"command": "after-1"}),
           ("execute_bash", {"command": "after-2"})]


# ── host mode ────────────────────────────────────────────────────────────

class _AsyncTimeline:
    def __init__(self, delay=0.1):
        self.delay, self.running, self.max_running, self.spans = delay, 0, 0, {}

    async def __call__(self, sbx, cmd, timeout=600, envs=None, **kw):
        start = time.monotonic()
        self.running += 1
        self.max_running = max(self.max_running, self.running)
        try:
            await asyncio.sleep(self.delay)
        finally:
            self.running -= 1
        self.spans[cmd] = (start, time.monotonic())
        return {"exit_code": 0, "stdout": f"out:{cmd}", "stderr": ""}


def _host_client(calls):
    def _resp(content=None, tool_calls=None):
        msg = MagicMock()
        msg.role, msg.content, msg.tool_calls = "assistant", content, tool_calls
        msg.reasoning_content = None
        msg.model_dump = lambda **kw: {"role": "assistant", "content": content}
        r = MagicMock()
        r.choices = [MagicMock(message=msg)]
        r.usage = None
        return r
    tcs = [_tc(f"c{i}", n, a) for i, (n, a) in enumerate(calls)]
    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=[_resp(tool_calls=tcs), _resp(content="DONE")])
    return client


def _host(monkeypatch, calls, tl):
    client = _host_client(calls)
    client.with_options.return_value = client
    monkeypatch.setattr(agent_loop, "get_async_client", lambda model: client)
    monkeypatch.setattr(subagent_host, "execute_bash_async",
                        AsyncMock(return_value={"exit_code": 0, "stdout": "", "stderr": ""}))
    monkeypatch.setattr(subagent_host, "dispatch_bash", tl)
    return client


def _tool_msgs(messages):
    return [m for m in messages if isinstance(m, dict) and m.get("role") == "tool"]


class TestHostLoop:
    @pytest.mark.asyncio
    async def test_bash_calls_run_together_in_order(self, monkeypatch):
        tl = _AsyncTimeline()
        client = _host(monkeypatch, BASH3, tl)
        res = await subagent_host.run_subagent_host(MagicMock(), "w", "task")
        assert res["result"] == "DONE" and res["tool_calls_count"] == 3
        assert tl.max_running == 3
        msgs = _tool_msgs(client.chat.completions.create.call_args_list[1].kwargs["messages"])
        assert [m["tool_call_id"] for m in msgs] == ["c0", "c1", "c2"]
        assert "out:cmd-b" in msgs[1]["content"]

    @pytest.mark.asyncio
    async def test_edit_file_is_a_barrier(self, monkeypatch):
        tl = _AsyncTimeline(delay=0.05)
        _host(monkeypatch, BARRIER, tl)
        span = {}

        async def edit(sbx, args, read_only_dirs=()):
            span["start"] = time.monotonic()
            await asyncio.sleep(0.05)
            span["end"] = time.monotonic()
            return {"exit_code": 0, "stdout": "ok", "stderr": ""}
        monkeypatch.setattr(subagent_host, "edit_file_async", edit)
        await subagent_host.run_subagent_host(MagicMock(), "w", "task")
        assert tl.spans["before"][1] <= span["start"]
        assert span["end"] <= min(tl.spans["after-1"][0], tl.spans["after-2"][0])
        assert tl.max_running == 2

    @pytest.mark.asyncio
    async def test_kill_switch(self, monkeypatch):
        monkeypatch.setattr(subagent_host.config, "parallel_tool_calls", False)
        tl = _AsyncTimeline(delay=0.02)
        _host(monkeypatch, BASH3, tl)
        await subagent_host.run_subagent_host(MagicMock(), "w", "task")
        assert tl.max_running == 1


# ── sandbox mode (the CLI) ───────────────────────────────────────────────

@pytest.fixture(scope="module")
def sub_cli():
    spec = importlib.util.spec_from_file_location(
        "dra_subagent_cli_par", os.path.join(ROOT, "cli_tools", "dra_subagent.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["dra_subagent_cli_par"] = mod
    spec.loader.exec_module(mod)
    return mod


class _ThreadTimeline:
    def __init__(self, delay=0.15):
        self.delay, self.running, self.max_running, self.spans = delay, 0, 0, {}
        self.lock = threading.Lock()

    def __call__(self, cmd, timeout=600):
        start = time.monotonic()
        with self.lock:
            self.running += 1
            self.max_running = max(self.max_running, self.running)
        time.sleep(self.delay)
        with self.lock:
            self.running -= 1
        self.spans[cmd] = (start, time.monotonic())
        return {"exit_code": 0, "stdout": f"out:{cmd}", "stderr": ""}


def _cli(sub_cli, monkeypatch, tmp_path, calls, tl):
    import openai
    seen = []

    class _Msg:
        def __init__(self, content, tool_calls=None):
            self.role, self.content, self.tool_calls = "assistant", content, tool_calls

    tcs = [type("TC", (), {"id": f"c{i}", "function": type("F", (), {
        "name": n, "arguments": json.dumps(a)})})() for i, (n, a) in enumerate(calls)]

    class _Resp:
        def __init__(self, msg):
            self.choices = [type("C", (), {"message": msg})()]
            self.usage = None

    class _Completions:
        def create(self, **kw):
            seen.append(kw)
            return _Resp(_Msg(None, tcs) if len(seen) == 1 else _Msg("done"))

    class _Client:
        def __init__(self, **kw):
            self.chat = type("Ch", (), {"completions": _Completions()})()

    monkeypatch.setattr(openai, "OpenAI", _Client)
    monkeypatch.setenv("DRA_SUBAGENT_API_KEY", "k")
    monkeypatch.setenv("DRA_DEADLINE", "")
    monkeypatch.setattr(sub_cli, "_allocate_work_dir", lambda name: str(tmp_path))
    monkeypatch.setattr(sub_cli, "_read_todo", lambda: "")
    monkeypatch.setattr(sub_cli, "_save_subagent_log", lambda **kw: None)
    monkeypatch.setattr(sub_cli, "execute_bash_local", tl)
    return seen


class TestCliLoop:
    def test_bash_calls_run_together_in_order(self, sub_cli, monkeypatch, tmp_path):
        tl = _ThreadTimeline()
        seen = _cli(sub_cli, monkeypatch, tmp_path, BASH3, tl)
        res = sub_cli.run_subagent("w", "task", overall_timeout=60)
        assert res["result"] == "done" and res["tool_calls_count"] == 3
        assert tl.max_running == 3
        msgs = _tool_msgs(seen[1]["messages"])
        assert [m["tool_call_id"] for m in msgs] == ["c0", "c1", "c2"]
        assert "out:cmd-c" in msgs[2]["content"]

    def test_edit_file_is_a_barrier(self, sub_cli, monkeypatch, tmp_path):
        tl = _ThreadTimeline(delay=0.05)
        _cli(sub_cli, monkeypatch, tmp_path, BARRIER, tl)
        span = {}

        def edit(args):
            span["start"] = time.monotonic()
            time.sleep(0.05)
            span["end"] = time.monotonic()
            return {"exit_code": 0, "stdout": "ok", "stderr": ""}
        monkeypatch.setattr(sub_cli, "edit_file_local", edit)
        sub_cli.run_subagent("w", "task", overall_timeout=60)
        assert tl.spans["before"][1] <= span["start"]
        assert span["end"] <= min(tl.spans["after-1"][0], tl.spans["after-2"][0])
        assert tl.max_running == 2

    def test_kill_switch(self, sub_cli, monkeypatch, tmp_path):
        monkeypatch.setattr(sub_cli, "PARALLEL_TOOLS", False)
        tl = _ThreadTimeline(delay=0.02)
        _cli(sub_cli, monkeypatch, tmp_path, BASH3, tl)
        sub_cli.run_subagent("w", "task", overall_timeout=60)
        assert tl.max_running == 1

    @pytest.mark.parametrize("on,value", [(True, "1"), (False, "0")])
    def test_the_host_hands_its_switch_to_the_sandbox(self, monkeypatch, on, value):
        from sandbox import sandbox_manager
        monkeypatch.setattr(sandbox_manager.config, "parallel_tool_calls", on)
        ctx = sandbox_manager.SharedSandboxContext()
        assert ctx.sandbox_envs["DRA_PARALLEL_TOOLS"] == value
