"""A tool call to a name that is not a tool — usually one of our CLIs called as
if it were a function (measured: 61 of 10,956 calls, e.g. {"path": …} to `dra-look`,
{"question": …} to `dra-ask`). It is never run; the reply tells the model how
to run the CLI, and the feed shows the call as not run, in every loop."""

import importlib.util
import json
import os
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent import markers, subagent_trace as st
from core import config as cfg
from tests.test_agent_loop import (
    _make_stream_chunk,
    _MockStreamResponse,
    _patch_ctx,
    _sse_events,
)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(scope="module")
def cli():
    spec = importlib.util.spec_from_file_location(
        "dra_subagent_cli_unknown", os.path.join(ROOT, "cli_tools", "dra_subagent.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["dra_subagent_cli_unknown"] = mod
    spec.loader.exec_module(mod)
    return mod


class TestMessage:
    @pytest.mark.parametrize("name", ["dra-look", "dra_open_url", "dra-ask", " dra-mcp "])
    def test_a_cli_name_gets_the_way_to_run_it(self, name):
        msg = markers.unknown_tool_message(name)
        cli_name = name.strip().replace("_", "-")
        assert msg.startswith(f"Unknown tool {name!r}; available tools: execute_bash, edit_file.")
        assert f"`{cli_name}` is a command-line program" in msg and "run it with execute_bash" in msg

    @pytest.mark.parametrize("name", ["rm_rf", "", None, "search", "dra-unknown"])
    def test_anything_else_gets_the_plain_message(self, name):
        msg = markers.unknown_tool_message(name)
        assert "command-line program" not in msg and "available tools" in msg

    def test_every_cli_in_the_sandbox_is_known(self):
        installed = {f[:-3].replace("_", "-") for f in os.listdir(os.path.join(ROOT, "cli_tools"))
                     if f.startswith("dra_") and f.endswith(".py")}
        # dra-computer-use ships inside dra_desktop.py (dispatches on argv[0]);
        # dra-bridge-watch is the sub-agent bridge's own watcher, not the model's.
        assert (installed - {"dra-bridge-watch"}) | {"dra-computer-use"} == set(markers.CLI_TOOL_NAMES)

    def test_display(self):
        assert markers.unknown_call_display("dra-look", {"path": "/a.jpg"}) == '[未调用] dra-look {"path": "/a.jpg"}'
        assert markers.unknown_call_display("x", {"_malformed_arguments": "{bad"}) == "[未调用] x {bad"

    def test_the_sub_agent_cli_mirrors_it(self, cli):
        assert cli.CLI_TOOL_NAMES == markers.CLI_TOOL_NAMES
        for name in ("dra-look", "dra_ask", "rm_rf", None):
            assert cli.unknown_tool_message(name) == markers.unknown_tool_message(name)
        for args in ({"path": "/a"}, {"_malformed_arguments": "{"}, ["x"]):
            assert cli.unknown_call_display("dra-look", args) == markers.unknown_call_display("dra-look", args)


def _call_chunks(name, args):
    c, choice, delta, tc = MagicMock(), MagicMock(), MagicMock(), MagicMock()
    delta.content, delta.reasoning_content = "", ""
    tc.index, tc.id = 0, "call_1"
    tc.function.name, tc.function.arguments = name, json.dumps(args, ensure_ascii=False)
    delta.tool_calls = [tc]
    choice.delta, choice.finish_reason = delta, "tool_calls"
    c.choices = [choice]
    return [c]


class TestMainAgent:
    @pytest.mark.asyncio
    async def test_not_run_shown_as_not_run_and_told_how(self, mock_sandbox_class, mock_async_openai):
        from agent.agent_loop import AgentLoop
        rounds = iter([_call_chunks("dra-look", {"path": "/home/user/a.jpg"}),
                       [_make_stream_chunk("Done.", finish_reason="stop")]])
        mock_async_openai.chat.completions.create = AsyncMock(
            side_effect=lambda *a, **k: _MockStreamResponse(next(rounds)))
        loop = AgentLoop(user_question="q", history=[], model_name=cfg.config.model_name, max_tool_calls=5)
        loop.aclient = mock_async_openai
        _patch_ctx(loop)
        loop.execute_tool = AsyncMock(side_effect=AssertionError("an unknown tool must not run"))
        events = _sse_events([ev async for ev in loop.run_stream()])
        call = next(e for e in events if e["type"] == "tool_call")
        assert call["command"] == '[未调用] dra-look {"path": "/home/user/a.jpg"}'
        resp = json.loads(next(e for e in events if e["type"] == "tool_resp")["response"])
        assert resp["exit_code"] == -1 and "run it with execute_bash" in resp["stderr"]
        tool_msgs = [m for m in loop.messages if m.get("role") == "tool"]
        assert "`dra-look` is a command-line program" in tool_msgs[0]["content"]


class TestSubAgents:
    def test_sandbox_cli(self, cli, monkeypatch, tmp_path):
        import openai
        path = tmp_path / "trace.jsonl"
        monkeypatch.setenv("DRA_TRACE_FILE", str(path))
        monkeypatch.delenv("DRA_TRACE_PARENT", raising=False)
        monkeypatch.delenv("DRA_TRACE_CALL", raising=False)
        tc = type("TC", (), {"id": "c0", "function": type("F", (), {
            "name": "dra-open-url", "arguments": json.dumps({"url": "https://x.org"})})})()
        rounds = iter([("", [tc]), ("Done.", None)])
        seen = []

        class _Client:
            def __init__(self, **kw):
                def create(**kw):
                    seen.append([m for m in kw["messages"] if m.get("role") == "tool"])
                    content, tcs = next(rounds)
                    msg = type("M", (), {"role": "assistant", "content": content, "tool_calls": tcs})()
                    return type("R", (), {"choices": [type("C", (), {"message": msg})()], "usage": None})()
                self.chat = type("Ch", (), {"completions": type("Co", (), {"create": staticmethod(create)})()})()

        monkeypatch.setattr(openai, "OpenAI", _Client)
        monkeypatch.setenv("DRA_SUBAGENT_API_KEY", "k")
        monkeypatch.setenv("DRA_DEADLINE", "")
        monkeypatch.setattr(cli, "_allocate_work_dir", lambda name: str(tmp_path))
        monkeypatch.setattr(cli, "_read_todo", lambda: "")
        monkeypatch.setattr(cli, "_save_subagent_log", lambda **kw: None)
        monkeypatch.setattr(cli, "execute_bash_local", MagicMock(side_effect=AssertionError("must not run")))
        assert cli.run_subagent("scout", "t", overall_timeout=60)["result"] == "Done."
        reply = json.loads(seen[-1][0]["content"])
        assert reply["exit_code"] == -1 and "`dra-open-url` is a command-line program" in reply["stderr"]
        evs = [json.loads(x) for x in path.read_text().splitlines()]
        tool = next(e for e in evs if e["kind"] == "tool")
        assert tool["command"] == '[未调用] dra-open-url {"url": "https://x.org"}'
        assert st.normalize(tool)

    @pytest.mark.asyncio
    async def test_host_mode(self, monkeypatch):
        from agent import agent_loop, subagent_host
        from tests.test_subagent_trace import _hub

        def resp(content=None, tool_calls=None):
            msg = MagicMock()
            msg.role, msg.content, msg.tool_calls = "assistant", content, tool_calls
            r = MagicMock()
            r.choices, r.usage = [MagicMock(message=msg)], None
            return r
        t = MagicMock()
        t.id, t.type = "c0", "function"
        t.function.name, t.function.arguments = "dra-look", json.dumps({"path": "/a.png"})
        client = MagicMock()
        client.chat.completions.create = AsyncMock(side_effect=[resp(tool_calls=[t]), resp(content="Done.")])
        client.with_options.return_value = client
        monkeypatch.setattr(agent_loop, "get_async_client", lambda model: client)
        monkeypatch.setattr(subagent_host, "execute_bash_async",
                            AsyncMock(return_value={"exit_code": 0, "stdout": "", "stderr": ""}))
        monkeypatch.setattr(subagent_host, "dispatch_bash", AsyncMock(side_effect=AssertionError("must not run")))
        hub = _hub()
        res = await st.under(hub.link(3), lambda: subagent_host.run_subagent_host(MagicMock(), "w", "t"))
        assert res["result"] == "Done."
        sent = client.chat.completions.create.await_args_list[-1].kwargs["messages"]
        reply = json.loads(next(m for m in sent if m.get("role") == "tool")["content"])
        assert "`dra-look` is a command-line program" in reply["stderr"]
        tool = next(e for e in hub.trace_for(3).events if e["kind"] == "tool")
        assert tool["command"] == '[未调用] dra-look {"path": "/a.png"}'
