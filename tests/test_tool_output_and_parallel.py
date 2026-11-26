"""Tool output clipping (head + tail, spill to the sandbox) and parallel tool
calls within one model round."""

import asyncio
import json
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent import agent_loop as al
from agent.agent_loop import AgentLoop
from core import config as _config
from sandbox.sandbox_manager import spill_tool_output
from shared.context_compaction import TRUNCATED_TAG, clip_output
from tests.conftest import _make_mock_msg
from tests.test_agent_loop import (
    _make_stream_chunk,
    _MockStreamResponse,
    _patch_ctx,
    _sse_events,
)

# ── clip_output ──────────────────────────────────────────────────────────

class TestClipOutput:
    def test_short_text_untouched(self):
        assert clip_output("abc", 10) == "abc"
        assert clip_output("", 10) == ""

    def test_keeps_head_and_tail_drops_middle(self):
        text = "H" * 1000 + "M" * 5000 + "T" * 1000
        out = clip_output(text, 1500)
        assert out.startswith("H" * 900)
        assert out.endswith("T" * 400)        # the tail survives
        assert "M" * 100 not in out           # the middle is gone
        assert TRUNCATED_TAG in out
        assert "7,000 chars" in out           # the note gives the real size

    def test_kept_chars_respect_the_limit(self):
        text = "".join(f"line {i}\n" for i in range(5000))
        out = clip_output(text, 3000)
        head, _, rest = out.partition(TRUNCATED_TAG)
        tail = rest.split("\n\n", 1)[1]
        assert len(head.rstrip("\n")) + len(tail) <= 3000

    def test_cuts_at_line_boundaries(self):
        text = "".join(f"line {i:05d}\n" for i in range(2000))
        out = clip_output(text, 1200)
        head, _, rest = out.partition(TRUNCATED_TAG)
        tail = rest.split("\n\n", 1)[1]
        assert head.rstrip("\n").split("\n")[-1].startswith("line ")
        assert len(head.rstrip("\n").split("\n")[-1]) == len("line 00000")
        assert tail.startswith("line ")
        assert tail.endswith("line 01999\n")

    def test_spill_path_is_named(self):
        out = clip_output("x" * 500, 100, "/home/user/temp/tool_outputs/a.stdout.txt")
        assert "/home/user/temp/tool_outputs/a.stdout.txt" in out

    def test_no_line_breaks_still_clips(self):
        out = clip_output("~" * 10_000, 100)
        assert out.count("~") == 100
        assert TRUNCATED_TAG in out and len(out) < 400

    def test_view_cap_fits_under_stdout_cap(self):
        """edit_file view cuts at a line boundary under its own cap; the generic
        clip must never cut a view in the middle of a line."""
        c = _config.config
        assert c.edit_view_max_chars < c.tool_stdout_max_length


# ── spill ────────────────────────────────────────────────────────────────

class TestSpill:
    @pytest.mark.asyncio
    async def test_fits_no_write(self):
        sbx = MagicMock()
        assert await spill_tool_output(sbx, "small", "stdout") is None
        sbx.files.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_oversized_written_in_full(self):
        sbx = MagicMock()
        text = "y" * (_config.config.tool_stdout_max_length + 10)
        path = await spill_tool_output(sbx, text, "stdout")
        assert path.startswith("/home/user/temp/tool_outputs/")
        assert path.endswith(".stdout.txt")
        args = sbx.files.write.call_args[0]
        assert args == (path, text)

    @pytest.mark.asyncio
    async def test_stderr_uses_stderr_cap(self):
        sbx = MagicMock()
        text = "e" * (_config.config.tool_stderr_max_length + 1)
        assert (await spill_tool_output(sbx, text, "stderr")).endswith(".stderr.txt")

    @pytest.mark.asyncio
    async def test_write_failure_is_soft(self):
        sbx = MagicMock()
        sbx.files.write.side_effect = RuntimeError("disk full")
        text = "y" * (_config.config.tool_stdout_max_length + 10)
        assert await spill_tool_output(sbx, text, "stdout") is None


def _bash_loop(monkeypatch, sample_history, sample_question, dispatch):
    monkeypatch.setattr(al, "dispatch_bash", dispatch)
    loop = AgentLoop(user_question=sample_question, history=sample_history,
                     model_name=_config.config.model_name)
    sbx = MagicMock()
    sbx.commands.run.return_value = MagicMock(stdout="")
    loop.ctx = MagicMock()
    loop.ctx.ensure_sandbox = AsyncMock(return_value=sbx)
    loop.ctx.sandbox_envs = {}
    loop.ctx.excluded_root_dirs = set()
    return loop, sbx


class TestExecuteToolSpill:
    @pytest.mark.asyncio
    async def test_big_stdout_is_spilled_and_tail_kept(self, monkeypatch,
                                                       sample_history, sample_question):
        big = "start\n" + "z" * (_config.config.tool_stdout_max_length * 2) + "\nFINAL ERROR LINE\n"

        async def fake(sbx, cmd, timeout=600, envs=None, **kw):
            return {"exit_code": 1, "stdout": big, "stderr": ""}

        loop, sbx = _bash_loop(monkeypatch, sample_history, sample_question, fake)
        resp = json.loads(await loop.execute_tool("python big.py"))
        assert resp["exit_code"] == 1
        assert "FINAL ERROR LINE" in resp["stdout"]          # the tail survives
        assert resp["stdout"].startswith("start\n")
        path, content = sbx.files.write.call_args[0]
        assert content == big
        assert path in resp["stdout"]
        assert len(resp["stdout"]) < _config.config.tool_stdout_max_length + 600

    @pytest.mark.asyncio
    async def test_small_output_no_spill(self, monkeypatch, sample_history, sample_question):
        async def fake(sbx, cmd, timeout=600, envs=None, **kw):
            return {"exit_code": 0, "stdout": "ok", "stderr": ""}

        loop, sbx = _bash_loop(monkeypatch, sample_history, sample_question, fake)
        resp = json.loads(await loop.execute_tool("echo ok"))
        assert resp["stdout"] == "ok"
        sbx.files.write.assert_not_called()


# ── parallel tool calls ──────────────────────────────────────────────────

def _tc_delta(i, name, args):
    tc = MagicMock()
    tc.index = i
    tc.id = f"call_{i}"
    tc.function.name = name
    tc.function.arguments = json.dumps(args)
    return tc


def _multi_tool_chunk(calls):
    chunk = MagicMock()
    choice = MagicMock()
    delta = MagicMock()
    delta.content = ""
    delta.reasoning_content = ""
    delta.tool_calls = [_tc_delta(i, n, a) for i, (n, a) in enumerate(calls)]
    choice.delta = delta
    choice.finish_reason = "tool_calls"
    chunk.choices = [choice]
    return chunk


def _stream_client(calls):
    client = MagicMock()
    n = [0]

    async def _response(*a, **kw):
        n[0] += 1
        if n[0] == 1:
            return _MockStreamResponse([_multi_tool_chunk(calls)])
        return _MockStreamResponse([_make_stream_chunk("Done.", finish_reason="stop")])

    client.chat.completions.create = AsyncMock(side_effect=_response)
    return client


def _nonstream_client(calls):
    client = MagicMock()
    n = [0]

    async def _response(*a, **kw):
        n[0] += 1
        if n[0] == 1:
            tcs = []
            for i, (name, args) in enumerate(calls):
                tc = MagicMock()
                tc.id = f"call_{i}"
                tc.type = "function"
                tc.function.name = name
                tc.function.arguments = json.dumps(args)
                tcs.append(tc)
            msg = _make_mock_msg(role="assistant", content=None, tool_calls=tcs)
        else:
            msg = _make_mock_msg(role="assistant", content="Done.")
        resp = MagicMock()
        resp.choices = [MagicMock(message=msg)]
        resp.usage = None
        return resp

    client.chat.completions.create = AsyncMock(side_effect=_response)
    return client


class _Timeline:
    """Fake dispatch_bash recording when each command ran."""

    def __init__(self, delay=0.15):
        self.delay = delay
        self.spans = {}
        self.running = 0
        self.max_running = 0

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


def _loop_for(client, sample_history, sample_question):
    loop = AgentLoop(user_question=sample_question, history=sample_history,
                     model_name=_config.config.model_name, max_tool_calls=20)
    client.with_options.return_value = client
    loop.aclient = client
    _patch_ctx(loop)
    sbx = MagicMock()
    sbx.commands.run.return_value = MagicMock(stdout="")
    loop.ctx.ensure_sandbox = AsyncMock(return_value=sbx)
    return loop


def _tool_msgs(loop):
    return [m for m in loop.messages if isinstance(m, dict) and m.get("role") == "tool"]


THREE_BASH = [("execute_bash", {"command": c}) for c in ("cmd-a", "cmd-b", "cmd-c")]


class TestUserSeesWhatTheModelSaw:
    @pytest.mark.asyncio
    async def test_output_past_the_cap_keeps_its_end_and_stderr(
            self, monkeypatch, mock_sandbox_class, sample_history, sample_question):
        # The JSON around a clipped stdout + stderr is longer than the stdout
        # cap: it must reach the user and the DB whole, not cut at that cap.
        big = "start\n" + "z\n" * _config.config.tool_stdout_max_length + "FINAL LINE\n"

        async def fake(sbx, cmd, timeout=600, envs=None, **kw):
            return {"exit_code": 1, "stdout": big, "stderr": "STDERR LINE"}

        monkeypatch.setattr(al, "dispatch_bash", fake)
        loop = _loop_for(_stream_client([("execute_bash", {"command": "x"})]),
                         sample_history, sample_question)

        events = _sse_events([e async for e in loop.run_stream()])

        response = next(e for e in events if e["type"] == "tool_resp")["response"]
        assert len(response) > _config.config.tool_stdout_max_length
        assert response == _tool_msgs(loop)[0]["content"]
        parsed = json.loads(response)
        assert "FINAL LINE" in parsed["stdout"]
        assert parsed["stderr"] == "STDERR LINE"
        complete = next(e for e in events if e["type"] == "complete")
        seg = next(s for s in complete["segments"] if s["type"] == "tool_resp")
        assert seg["content"] == seg["responseText"] == response


class TestParallelStream:
    @pytest.mark.asyncio
    async def test_bash_calls_run_concurrently_results_in_order(
            self, monkeypatch, mock_sandbox_class, sample_history, sample_question):
        tl = _Timeline()
        monkeypatch.setattr(al, "dispatch_bash", tl)
        loop = _loop_for(_stream_client(THREE_BASH), sample_history, sample_question)

        events = _sse_events([e async for e in loop.run_stream()])

        assert tl.max_running == 3
        msgs = _tool_msgs(loop)
        assert [m["tool_call_id"] for m in msgs] == ["call_0", "call_1", "call_2"]
        assert ["out:cmd-a" in m["content"] for m in msgs] == [True, False, False]
        assert "out:cmd-c" in msgs[2]["content"]
        resp_idx = [e["index"] for e in events if e["type"] == "tool_resp"]
        call_idx = [e["index"] for e in events if e["type"] == "tool_call"]
        assert call_idx == [1, 2, 3] and resp_idx == [1, 2, 3]
        complete = [e for e in events if e["type"] == "complete"][0]
        assert complete["ok"] and complete["search_count"] == 3
        # every call of the group is labelled — live event and persisted segment
        for e in (e for e in events if e["type"] == "tool_call"):
            assert (e["parallel_group"], e["parallel_size"]) == (1, 3)
        segs = [s for s in complete["segments"] if s["type"] == "tool_call"]
        assert [(s["parallelGroup"], s["parallelSize"]) for s in segs] == [(1, 3)] * 3

    @pytest.mark.asyncio
    async def test_kill_switch_runs_sequentially(
            self, monkeypatch, mock_sandbox_class, sample_history, sample_question):
        monkeypatch.setattr(al.config, "parallel_tool_calls", False)
        tl = _Timeline(delay=0.02)
        monkeypatch.setattr(al, "dispatch_bash", tl)
        loop = _loop_for(_stream_client(THREE_BASH), sample_history, sample_question)
        _ = [e async for e in loop.run_stream()]
        assert tl.max_running == 1
        assert len(_tool_msgs(loop)) == 3

    @pytest.mark.asyncio
    async def test_edit_file_is_a_barrier(
            self, monkeypatch, mock_sandbox_class, sample_history, sample_question):
        tl = _Timeline(delay=0.05)
        monkeypatch.setattr(al, "dispatch_bash", tl)
        calls = [("execute_bash", {"command": "before"}),
                 ("edit_file", {"action": "create", "path": "a.md", "file_text": "x"}),
                 ("execute_bash", {"command": "after-1"}),
                 ("execute_bash", {"command": "after-2"})]
        loop = _loop_for(_stream_client(calls), sample_history, sample_question)
        edit_span = {}

        async def fake_edit(args):
            edit_span["start"] = time.monotonic()
            await asyncio.sleep(0.05)
            edit_span["end"] = time.monotonic()
            return json.dumps({"exit_code": 0, "stdout": "edited", "stderr": ""})

        loop.execute_edit = fake_edit
        events = _sse_events([e async for e in loop.run_stream()])

        # only the pair after the edit is a group; the lone calls carry nothing
        calls = [e for e in events if e["type"] == "tool_call"]
        assert [e.get("parallel_group") for e in calls] == [None, None, 3, 3]
        assert [e.get("parallel_size") for e in calls] == [None, None, 2, 2]
        assert tl.spans["before"][1] <= edit_span["start"]
        assert edit_span["end"] <= tl.spans["after-1"][0]
        assert edit_span["end"] <= tl.spans["after-2"][0]
        assert tl.max_running == 2   # the two after the edit ran together
        assert [m["tool_call_id"] for m in _tool_msgs(loop)] == [
            "call_0", "call_1", "call_2", "call_3"]

    @pytest.mark.asyncio
    async def test_closing_the_stream_cancels_running_siblings(
            self, monkeypatch, mock_sandbox_class, sample_history, sample_question):
        cancelled = []
        never = asyncio.Event()

        async def dispatch(sbx, cmd, timeout=600, envs=None, **kw):
            if cmd == "cmd-a":
                return {"exit_code": 0, "stdout": "a", "stderr": ""}
            try:
                await never.wait()
            except asyncio.CancelledError:
                cancelled.append(cmd)
                raise
            return {"exit_code": 0, "stdout": "", "stderr": ""}

        monkeypatch.setattr(al, "dispatch_bash", dispatch)
        loop = _loop_for(_stream_client(THREE_BASH), sample_history, sample_question)
        agen = loop.run_stream()
        async for raw in agen:
            if '"tool_resp"' in raw:
                break
        await agen.aclose()
        assert sorted(cancelled) == ["cmd-b", "cmd-c"]

    @pytest.mark.asyncio
    async def test_single_call_unchanged(
            self, monkeypatch, mock_sandbox_class, sample_history, sample_question):
        tl = _Timeline(delay=0.01)
        monkeypatch.setattr(al, "dispatch_bash", tl)
        loop = _loop_for(_stream_client([("execute_bash", {"command": "solo"})]),
                         sample_history, sample_question)
        spy = AsyncMock(wraps=loop._prestart_bash)
        loop._prestart_bash = spy
        events = _sse_events([e async for e in loop.run_stream()])
        spy.assert_not_called()
        assert "parallel_group" not in [e for e in events if e["type"] == "tool_call"][0]
        assert "out:solo" in _tool_msgs(loop)[0]["content"]


class TestParallelNonStream:
    @pytest.mark.asyncio
    async def test_bash_calls_run_concurrently(
            self, monkeypatch, mock_sandbox_class, sample_history, sample_question):
        tl = _Timeline()
        monkeypatch.setattr(al, "dispatch_bash", tl)
        loop = _loop_for(_nonstream_client(THREE_BASH), sample_history, sample_question)
        result = await loop.run_nonstream()
        assert result["ok"] and result["search_count"] == 3
        assert tl.max_running == 3
        msgs = _tool_msgs(loop)
        assert [m["tool_call_id"] for m in msgs] == ["call_0", "call_1", "call_2"]
        assert "out:cmd-b" in msgs[1]["content"]

    @pytest.mark.asyncio
    async def test_group_after_edit_starts_after_it(
            self, monkeypatch, mock_sandbox_class, sample_history, sample_question):
        tl = _Timeline(delay=0.05)
        monkeypatch.setattr(al, "dispatch_bash", tl)
        calls = [("execute_bash", {"command": "b1"}),
                 ("execute_bash", {"command": "b2"}),
                 ("edit_file", {"action": "create", "path": "a.md", "file_text": "x"}),
                 ("execute_bash", {"command": "b3"}),
                 ("execute_bash", {"command": "b4"})]
        loop = _loop_for(_nonstream_client(calls), sample_history, sample_question)
        edit_span = {}

        async def fake_edit(args):
            edit_span["start"] = time.monotonic()
            await asyncio.sleep(0.03)
            edit_span["end"] = time.monotonic()
            return json.dumps({"exit_code": 0, "stdout": "edited", "stderr": ""})

        loop.execute_edit = fake_edit
        result = await loop.run_nonstream()
        assert result["ok"]
        assert max(tl.spans["b1"][1], tl.spans["b2"][1]) <= edit_span["start"]
        assert edit_span["end"] <= min(tl.spans["b3"][0], tl.spans["b4"][0])
        assert tl.max_running == 2
