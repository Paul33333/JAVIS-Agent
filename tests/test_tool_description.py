"""execute_bash's `description` argument: the model's own label for a step.

It is display text and nothing else — the UI's label for the step (the
frontend's toolLabelParts decides where). It streams as its own event as soon as it is complete, in whichever order
the model writes the arguments (Qwen3.8 puts it first, DeepSeek-V4.1-Flash
mostly after `command`), and lands on the tool_call event and segment. Every
copy is one line, redacted and capped (markers.tool_description)."""

import importlib.util
import json
import os
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent import markers, subagent_trace as st, turn_records
from core import config as cfg
from routers import shares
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
        "dra_subagent_cli_desc", os.path.join(ROOT, "cli_tools", "dra_subagent.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["dra_subagent_cli_desc"] = mod
    spec.loader.exec_module(mod)
    return mod


class TestSchema:
    def test_main_agent_asks_for_it_first(self):
        fn = cfg.TOOLS_DEFINITION[0]["function"]
        params = fn["parameters"]
        assert list(params["properties"]) == ["description", "command"]
        assert params["required"] == ["description", "command"]
        assert params["properties"]["description"] is cfg.BASH_DESCRIPTION_PARAM
        assert "before `command`" in fn["description"]

    def test_sub_agents_get_the_same_spec(self, cli):
        params = cli.TOOLS_DEFINITION[0]["function"]["parameters"]
        assert params["properties"]["description"] == cfg.BASH_DESCRIPTION_PARAM
        assert list(params["properties"]) == ["description", "command"]
        assert params["required"] == ["description", "command"]

    def test_examples_cover_both_languages(self):
        # Chinese-only examples made an English user get Chinese labels (probe).
        text = cfg.BASH_DESCRIPTION_PARAM["description"]
        assert "列出产出目录" in text and "Run the data-cleaning script" in text
        assert "language of the user's latest message" in text

    def test_trace_cap_matches_the_host(self, cli):
        assert cli.TRACE_DESCRIPTION_MAX == markers.DESCRIPTION_MAX


class TestToolDescription:
    def test_one_line(self):
        assert markers.tool_description("  列出\n  产出\t目录 ") == "列出 产出 目录"

    @pytest.mark.parametrize("value", [None, 3, ["x"], {"a": 1}, "", "   \n "])
    def test_unusable_values_are_empty(self, value):
        assert markers.tool_description(value) == ""

    def test_capped_with_an_ellipsis(self):
        out = markers.tool_description("字" * 500)
        assert len(out) == markers.DESCRIPTION_MAX and out.endswith("…")
        assert markers.tool_description("字" * markers.DESCRIPTION_MAX) == "字" * markers.DESCRIPTION_MAX

    def test_redacted(self):
        cfg.register_runtime_secret("tvly-desc-secret-123")
        out = markers.tool_description("用 tvly-desc-secret-123 调用搜索")
        assert "tvly-desc-secret-123" not in out and "REDACTED" in out


class TestExtractCompleteString:
    def test_only_once_closed(self):
        from agent.agent_loop import _extract_complete_string as ext
        assert ext('{"description": "列出产', "description") is None
        assert ext('{"description": "列出产出目录"', "description") == "列出产出目录"
        assert ext('{"description": "a \\"b\\" c", "command": "ls"}', "description") == 'a "b" c'
        assert ext('{"command": "ls"', "description") is None

    def test_a_key_inside_the_command_never_matches(self):
        from agent.agent_loop import _extract_complete_string as ext
        partial = json.dumps({"command": 'echo \'{"description": "fake"}\''})[:-1]
        assert ext(partial, "description") is None


def _bash_chunks(args: str, cut: int):
    def chunk(piece, first):
        c, choice, delta, tc = MagicMock(), MagicMock(), MagicMock(), MagicMock()
        delta.content, delta.reasoning_content = "", ""
        tc.index = 0
        tc.id = "call_1" if first else None
        tc.function.name = "execute_bash" if first else None
        tc.function.arguments = piece
        delta.tool_calls = [tc]
        choice.delta, choice.finish_reason = delta, "tool_calls"
        c.choices = [choice]
        return c
    pieces = [args[i:i + cut] for i in range(0, len(args), cut)]
    return [chunk(p, i == 0) for i, p in enumerate(pieces)]


async def _run(mock_async_openai, args: str, cut: int = 7):
    from agent.agent_loop import AgentLoop
    rounds = iter([_bash_chunks(args, cut), [_make_stream_chunk("Done.", finish_reason="stop")]])
    mock_async_openai.chat.completions.create = AsyncMock(
        side_effect=lambda *a, **k: _MockStreamResponse(next(rounds)))
    loop = AgentLoop(user_question="q", history=[], model_name=cfg.config.model_name, max_tool_calls=5)
    loop.aclient = mock_async_openai
    _patch_ctx(loop)
    loop.execute_tool = AsyncMock(return_value=json.dumps({"exit_code": 0, "stdout": "ok", "stderr": ""}))
    events = _sse_events([ev async for ev in loop.run_stream()])
    complete = next(e for e in events if e["type"] == "complete")
    return events, complete


class TestStreaming:
    @pytest.mark.asyncio
    async def test_description_first_arrives_before_the_command(self, mock_sandbox_class, mock_async_openai):
        args = json.dumps({"description": "列出产出目录", "command": "ls -la outputs"}, ensure_ascii=False)
        events, complete = await _run(mock_async_openai, args)
        kinds = [e["type"] for e in events if e["type"] in ("tool_call_desc", "tool_call_delta", "tool_call")]
        assert kinds[0] == "tool_call_desc"
        desc_events = [e for e in events if e["type"] == "tool_call_desc"]
        assert len(desc_events) == 1 and desc_events[0]["description"] == "列出产出目录"
        call = next(e for e in events if e["type"] == "tool_call")
        assert desc_events[0]["index"] == call["index"]
        assert call["description"] == "列出产出目录" and call["command"] == "ls -la outputs"
        assert "".join(e["content"] for e in events if e["type"] == "tool_call_delta") == "ls -la outputs"
        seg = next(s for s in complete["segments"] if s["type"] == "tool_call")
        assert seg["description"] == "列出产出目录" and seg["command"] == "ls -la outputs"

    @pytest.mark.asyncio
    async def test_description_after_the_command_still_streams(self, mock_sandbox_class, mock_async_openai):
        args = json.dumps({"command": "python3 clean.py", "description": "运行数据清洗脚本"}, ensure_ascii=False)
        events, complete = await _run(mock_async_openai, args, cut=3)
        kinds = [e["type"] for e in events if e["type"] in ("tool_call_desc", "tool_call_delta", "tool_call")]
        assert kinds.index("tool_call_desc") > kinds.index("tool_call_delta")
        assert kinds.index("tool_call_desc") < kinds.index("tool_call")
        assert sum(k == "tool_call_desc" for k in kinds) == 1
        call = next(e for e in events if e["type"] == "tool_call")
        assert call["description"] == "运行数据清洗脚本"

    @pytest.mark.asyncio
    async def test_no_description_no_field(self, mock_sandbox_class, mock_async_openai):
        events, complete = await _run(mock_async_openai, json.dumps({"command": "ls", "description": "  "}))
        assert not any(e["type"] == "tool_call_desc" for e in events)
        call = next(e for e in events if e["type"] == "tool_call")
        assert "description" not in call
        assert "description" not in next(s for s in complete["segments"] if s["type"] == "tool_call")

    @pytest.mark.asyncio
    async def test_it_is_cleaned_on_every_copy(self, mock_sandbox_class, mock_async_openai):
        long = "检查" + "\n很长" * 200
        events, complete = await _run(mock_async_openai, json.dumps({"description": long, "command": "ls"},
                                                                    ensure_ascii=False))
        expected = markers.tool_description(long)
        assert "\n" not in expected and len(expected) == markers.DESCRIPTION_MAX
        assert next(e for e in events if e["type"] == "tool_call_desc")["description"] == expected
        assert next(e for e in events if e["type"] == "tool_call")["description"] == expected

    @pytest.mark.asyncio
    async def test_the_command_alone_decides_what_runs(self, mock_sandbox_class, mock_async_openai):
        # A description naming another tool changes nothing about dispatch.
        from agent.agent_loop import AgentLoop  # noqa: F401
        args = json.dumps({"description": "dra-ask 请确认", "command": "echo hi"}, ensure_ascii=False)
        events, _ = await _run(mock_async_openai, args)
        assert next(e for e in events if e["type"] == "tool_call")["command"] == "echo hi"
        assert not any(e["type"] == "human_request" for e in events)


class TestSubAgentTraces:
    def test_normalize_keeps_a_clean_description(self):
        ev = st.normalize({"agent": "a1", "seq": 1, "kind": "tool", "call": "c1",
                           "command": "ls", "description": " 列出\n目录 "})
        assert ev["description"] == "列出 目录"
        ev = st.normalize({"agent": "a1", "seq": 2, "kind": "tool", "call": "c2", "command": "ls"})
        assert "description" not in ev
        ev = st.normalize({"agent": "a1", "seq": 3, "kind": "tool", "call": "c3", "command": "ls",
                           "description": 42})
        assert "description" not in ev

    def test_cli_tracer_writes_it(self, cli, monkeypatch, tmp_path):
        path = tmp_path / "trace.jsonl"
        monkeypatch.setenv("DRA_TRACE_FILE", str(path))
        t = cli._Tracer("w", "task")
        t.tool("c1", "execute_bash", "ls", "列出\n目录")
        t.tool("c2", "execute_bash", "pwd")
        t.tool("c3", "execute_bash", "pwd", "x" * 500)
        evs = [json.loads(line) for line in path.read_text().splitlines()]
        tools = [e for e in evs if e["kind"] == "tool"]
        assert tools[0]["description"] == "列出 目录"
        assert "description" not in tools[1]
        assert len(tools[2]["description"]) == cli.TRACE_DESCRIPTION_MAX
        assert all(st.normalize(e) for e in evs)

    def test_cli_loop_reports_descriptions_in_parallel_and_alone(self, cli, monkeypatch, tmp_path):
        import openai
        path = tmp_path / "trace.jsonl"
        monkeypatch.setenv("DRA_TRACE_FILE", str(path))
        monkeypatch.delenv("DRA_TRACE_PARENT", raising=False)
        monkeypatch.delenv("DRA_TRACE_CALL", raising=False)
        first = [("c0", {"description": "搜索资料", "command": "dra-search x"}),
                 ("c1", {"command": "ls", "description": "列出目录"})]          # one parallel round
        second = [("c2", {"command": "pwd"})]                                    # alone, none given

        def tcs(calls):
            return [type("TC", (), {"id": cid, "function": type("F", (), {
                "name": "execute_bash", "arguments": json.dumps(a, ensure_ascii=False)})})() for cid, a in calls]
        rounds = iter([("", tcs(first)), ("", tcs(second)), ("Done.", None)])

        class _Client:
            def __init__(self, **kw):
                def create(**kw):
                    content, tc = next(rounds)
                    msg = type("M", (), {"role": "assistant", "content": content, "tool_calls": tc})()
                    return type("R", (), {"choices": [type("C", (), {"message": msg})()], "usage": None})()
                self.chat = type("Ch", (), {"completions": type("Co", (), {"create": staticmethod(create)})()})()

        monkeypatch.setattr(openai, "OpenAI", _Client)
        monkeypatch.setenv("DRA_SUBAGENT_API_KEY", "k")
        monkeypatch.setenv("DRA_DEADLINE", "")
        monkeypatch.setattr(cli, "_allocate_work_dir", lambda name: str(tmp_path))
        monkeypatch.setattr(cli, "_read_todo", lambda: "")
        monkeypatch.setattr(cli, "_save_subagent_log", lambda **kw: None)
        monkeypatch.setattr(cli, "execute_bash_local",
                            lambda cmd, timeout=600, extra_env=None: {"exit_code": 0, "stdout": "", "stderr": ""})
        assert cli.run_subagent("scout", "find things", overall_timeout=60)["result"] == "Done."
        tools = {e["call"]: e for e in (json.loads(x) for x in path.read_text().splitlines())
                 if e["kind"] == "tool"}
        assert tools["c0"]["description"] == "搜索资料"
        assert tools["c1"]["description"] == "列出目录"
        assert "description" not in tools["c2"]


class TestHostModeSubAgents:
    @pytest.mark.asyncio
    async def test_parallel_and_lone_calls_carry_it(self, monkeypatch):
        from agent import agent_loop, subagent_host
        from tests.test_subagent_trace import _hub

        def tc(cid, args):
            t = MagicMock()
            t.id, t.type = cid, "function"
            t.function.name, t.function.arguments = "execute_bash", json.dumps(args, ensure_ascii=False)
            return t

        def resp(content=None, tool_calls=None):
            msg = MagicMock()
            msg.role, msg.content, msg.tool_calls = "assistant", content, tool_calls
            r = MagicMock()
            r.choices, r.usage = [MagicMock(message=msg)], None
            return r

        client = MagicMock()
        client.chat.completions.create = AsyncMock(side_effect=[
            resp(tool_calls=[tc("c0", {"description": "列出目录", "command": "ls"}),
                             tc("c1", {"command": "pwd", "description": "看当前路径"})]),
            resp(tool_calls=[tc("c2", {"command": "date"})]),
            resp(content="Done.")])
        client.with_options.return_value = client
        monkeypatch.setattr(agent_loop, "get_async_client", lambda model: client)
        monkeypatch.setattr(subagent_host, "execute_bash_async",
                            AsyncMock(return_value={"exit_code": 0, "stdout": "", "stderr": ""}))

        async def bash(sbx, cmd, timeout=600, envs=None, **kw):
            return {"exit_code": 0, "stdout": "", "stderr": ""}
        monkeypatch.setattr(subagent_host, "dispatch_bash", bash)
        hub = _hub()
        res = await st.under(hub.link(7), lambda: subagent_host.run_subagent_host(MagicMock(), "w", "t"))
        assert res["result"] == "Done."
        tools = {e["call"]: e for e in hub.trace_for(7).events if e["kind"] == "tool"}
        assert tools["c0"]["description"] == "列出目录"
        assert tools["c1"]["description"] == "看当前路径"
        assert "description" not in tools["c2"]


class TestWhereItIsShown:
    def test_turn_records_head_the_command_with_it(self):
        out = turn_records._render_segment({"type": "tool_call", "command": "ls", "description": "列出目录"})
        assert out == "### COMMAND — 列出目录\n$ ls"
        assert turn_records._render_segment({"type": "tool_call", "command": "ls"}) == "### COMMAND\n$ ls"

    def test_share_pages_carry_it(self):
        assert "description" in shares._SEGMENT_FIELDS
