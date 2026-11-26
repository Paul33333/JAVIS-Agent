"""Sub-agent nesting cap (config.subagent_max_depth, 3 levels below the main
agent), the same in both sub-agent modes: the in-sandbox CLI refuses past it
(exit 3, before any model call), the host-mode dispatcher refuses the same way
instead of falling back to the sandbox, every level hands its own level to its
commands, and the deepest level is told it cannot delegate."""

import importlib.util
import json
import os
import subprocess
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent import agent_loop, subagent_host
from core.config import config

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLI_PATH = os.path.join(ROOT, "cli_tools", "dra_subagent.py")


@pytest.fixture(scope="module")
def cli():
    spec = importlib.util.spec_from_file_location("dra_subagent_cli_depth", CLI_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["dra_subagent_cli_depth"] = mod
    spec.loader.exec_module(mod)
    return mod


class TestDriftGuards:
    def test_cli_default_matches_config(self, cli):
        assert config.subagent_max_depth == 3
        assert cli.MAX_DEPTH == config.subagent_max_depth

    def test_sandbox_gets_the_cap(self):
        from sandbox import sandbox_manager
        envs = sandbox_manager.SharedSandboxContext().sandbox_envs
        assert envs["DRA_SUBAGENT_MAX_DEPTH"] == str(config.subagent_max_depth)


class TestCliDepth:
    @pytest.mark.parametrize("env,level", [(None, 1), ("0", 1), ("1", 2), ("2", 3), ("x", 1), ("-4", 1)])
    def test_level_from_env(self, cli, monkeypatch, env, level):
        if env is None:
            monkeypatch.delenv("DRA_SUBAGENT_DEPTH", raising=False)
        else:
            monkeypatch.setenv("DRA_SUBAGENT_DEPTH", env)
        assert cli.subagent_depth() == level

    def test_note_only_at_the_deepest_level(self, cli):
        assert cli.depth_note(1, 3) == "" and cli.depth_note(2, 3) == ""
        assert "dra-subagent" in cli.depth_note(3, 3) and "3 of 3" in cli.depth_note(3, 3)

    def test_real_process_refuses_past_the_cap(self, tmp_path):
        """The actual CLI, as the sandbox runs it: no API key, no model call —
        the refusal comes first."""
        env = {k: v for k, v in os.environ.items() if not k.startswith("DRA_")}
        env.update({"DRA_SUBAGENT_DEPTH": "3", "DRA_SUBAGENT_MAX_DEPTH": "3",
                    "DRA_TRACE_FILE": str(tmp_path / "t.jsonl")})
        p = subprocess.run([sys.executable, CLI_PATH, "deep", "--task", "t"],
                           capture_output=True, text=True, env=env, timeout=60)
        assert p.returncode == 3
        assert "refused" in p.stderr and "level 4" in p.stderr
        assert p.stdout == ""
        assert not (tmp_path / "t.jsonl").exists()   # not even a trace start

    def test_commands_carry_our_level(self, cli, monkeypatch):
        seen = {}

        class _Popen:
            def __init__(self, cmd, env=None, **kw):
                seen.update(env)
                self.pid, self.returncode = 1, 0

            def communicate(self, timeout=None):
                return "", ""
        monkeypatch.setattr(cli.subprocess, "Popen", _Popen)
        monkeypatch.setattr(cli, "_CURRENT_DEPTH", 2)
        cli._run_shell("true", 30)
        assert seen["DRA_SUBAGENT_DEPTH"] == "2" and seen["DRA_IN_SUBAGENT"] == "1"

    @pytest.mark.parametrize("parent,noted", [("1", False), ("2", True)])
    def test_loop_prompt_and_level(self, cli, monkeypatch, tmp_path, parent, noted):
        import openai
        seen = []

        class _Client:
            def __init__(self, **kw):
                def create(**kw):
                    seen.append(kw["messages"][0]["content"])
                    msg = type("M", (), {"role": "assistant", "content": "done", "tool_calls": None})()
                    return type("R", (), {"choices": [type("C", (), {"message": msg})()], "usage": None})()
                self.chat = type("Ch", (), {"completions": type("Co", (), {"create": staticmethod(create)})()})()

        monkeypatch.setattr(openai, "OpenAI", _Client)
        monkeypatch.setenv("DRA_SUBAGENT_API_KEY", "k")
        monkeypatch.setenv("DRA_DEADLINE", "")
        monkeypatch.setenv("DRA_SUBAGENT_DEPTH", parent)
        monkeypatch.setattr(cli, "MAX_DEPTH", 3)
        monkeypatch.setattr(cli, "_CURRENT_DEPTH", None)
        monkeypatch.setattr(cli, "_allocate_work_dir", lambda name: str(tmp_path))
        monkeypatch.setattr(cli, "_read_todo", lambda: "")
        monkeypatch.setattr(cli, "_save_subagent_log", lambda **kw: None)
        cli.run_subagent("w", "task", overall_timeout=60)
        assert ("deepest allowed sub-agent level" in seen[0]) is noted
        assert cli._CURRENT_DEPTH == int(parent) + 1


# ── host sub-agent mode ──────────────────────────────────────────────────

def _client(*rounds):
    def _resp(content=None, tool_calls=None):
        msg = MagicMock()
        msg.role, msg.content, msg.tool_calls = "assistant", content, tool_calls
        r = MagicMock()
        r.choices = [MagicMock(message=msg)]
        r.usage = None
        return r

    def _tc(cid, cmd):
        tc = MagicMock()
        tc.id, tc.type = cid, "function"
        tc.function.name, tc.function.arguments = "execute_bash", json.dumps({"command": cmd})
        return tc

    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=[
        _resp(content=text, tool_calls=[_tc("c1", cmd)] if cmd else None) for text, cmd in rounds])
    client.with_options.return_value = client
    return client


class TestHostDepth:
    @pytest.fixture(autouse=True)
    def host_mode(self, monkeypatch):
        monkeypatch.setattr(subagent_host.config, "subagent_mode", "host")

    @pytest.mark.asyncio
    async def test_boundary(self, monkeypatch):
        """depth = the dispatching agent's level: level 3 may not start a 4th."""
        started, sandboxed = [], []

        async def fake_run(sbx, name, task, depth=0, **kw):
            started.append(depth)
            return {"result": "ok", "tool_calls_count": 0, "execution_time": "", "work_dir": "", "exit_code": 0}

        async def fake_bash(sbx, cmd, timeout=600, envs=None):
            sandboxed.append(cmd)
            return {"exit_code": 0, "stdout": "", "stderr": ""}
        monkeypatch.setattr(subagent_host, "run_subagent_host", fake_run)
        monkeypatch.setattr(subagent_host, "execute_bash_async", fake_bash)

        ok = await subagent_host.dispatch_bash(MagicMock(), 'dra-subagent a --task "t"',
                                               depth=config.subagent_max_depth - 1)
        assert ok["exit_code"] == 0 and started == [config.subagent_max_depth - 1]
        no = await subagent_host.dispatch_bash(
            MagicMock(), 'dra-subagent a --task "t" > /tmp/a.txt &\ndra-subagent b --task "t" &\nwait',
            depth=config.subagent_max_depth)
        assert started == [config.subagent_max_depth - 1] and sandboxed == []
        assert no["stderr"].count("refused") == 2

    @pytest.mark.asyncio
    async def test_deepest_host_agent_is_told_and_refused(self, monkeypatch):
        """A level-3 host sub-agent: its prompt says it cannot delegate, and when
        it tries anyway the attempt comes back refused — its own level rides
        DRA_SUBAGENT_DEPTH for anything that falls back to the sandbox CLI."""
        client = _client(("try", 'dra-subagent deeper --task "x"'), ("did it myself", None))
        monkeypatch.setattr(agent_loop, "get_async_client", lambda model: client)
        envs_seen = []

        async def bash(sbx, cmd, timeout=600, envs=None):
            envs_seen.append(envs)
            return {"exit_code": 0, "stdout": "", "stderr": ""}
        monkeypatch.setattr(subagent_host, "execute_bash_async", bash)

        res = await subagent_host.run_subagent_host(MagicMock(), "w", "t",
                                                    depth=config.subagent_max_depth - 1)
        assert res["result"] == "did it myself"
        msgs = client.chat.completions.create.call_args_list[1].kwargs["messages"]
        assert "deepest allowed sub-agent level" in msgs[0]["content"]
        tool = json.loads(next(m for m in msgs if m["role"] == "tool")["content"])
        assert tool["exit_code"] == 3 and "refused" in tool["stderr"]
        assert all(e.get("DRA_SUBAGENT_DEPTH") == str(config.subagent_max_depth)
                   for e in envs_seen if e and "DRA_IN_SUBAGENT" in e)

    @pytest.mark.asyncio
    async def test_shallower_agents_are_not_told(self, monkeypatch):
        client = _client(("done", None))
        monkeypatch.setattr(agent_loop, "get_async_client", lambda model: client)
        monkeypatch.setattr(subagent_host, "execute_bash_async",
                            AsyncMock(return_value={"exit_code": 0, "stdout": "", "stderr": ""}))
        await subagent_host.run_subagent_host(MagicMock(), "w", "t", depth=0)
        msgs = client.chat.completions.create.call_args_list[0].kwargs["messages"]
        assert "deepest allowed" not in msgs[0]["content"]
