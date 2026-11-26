"""Failed-turn semantics (ok/error instead of a fake answer) and context-window
compaction for AgentLoop."""

import json
from unittest.mock import AsyncMock

import pytest

from agent.agent_loop import AgentLoop, is_context_length_error
from core.config import config
from shared import context_compaction as cc
from tests.test_agent_loop import (
    _make_stream_chunk,
    _make_tool_call_stream_chunk,
    _MockStreamResponse,
    _patch_ctx,
    _sse_events,
)


def _loop(sample_history, sample_question, client, **kw):
    loop = AgentLoop(user_question=sample_question, history=sample_history,
                     model_name=config.model_name, max_tool_calls=kw.pop("max_tool_calls", 5), **kw)
    client.with_options.return_value = client
    loop.aclient = client
    _patch_ctx(loop)
    loop.execute_tool = AsyncMock(return_value=json.dumps(
        {"exit_code": 0, "stdout": "out", "stderr": ""}))
    return loop


def _complete(events):
    done = [e for e in events if e["type"] == "complete"]
    assert len(done) == 1
    return done[0]


# ── Failed turns ─────────────────────────────────────────────────────────

class TestFailedTurn:
    @pytest.mark.asyncio
    async def test_stream_failure_is_flagged_not_passed_off_as_answer(
            self, mock_sandbox_class, mock_async_openai, sample_history, sample_question):
        calls = [0]

        async def _response(*a, **kw):
            calls[0] += 1
            if calls[0] == 1:
                return _MockStreamResponse([
                    _make_stream_chunk("Let me search first.", ""),
                    _make_tool_call_stream_chunk("ls", finish="tool_calls")])
            raise RuntimeError("upstream 500")

        mock_async_openai.chat.completions.create = AsyncMock(side_effect=_response)
        loop = _loop(sample_history, sample_question, mock_async_openai)
        events = _sse_events([e async for e in loop.run_stream()])

        assert any(e["type"] == "error" for e in events)
        c = _complete(events)
        assert c["ok"] is False
        assert "upstream 500" in c["error"]
        # The narration is still there (it streamed), but flagged by ok=False
        assert c["answer"] == "Let me search first."
        # The error is no longer smuggled into the message list as an answer
        assert not any(isinstance(m, dict) and m.get("role") == "assistant"
                       and "upstream 500" in str(m.get("content")) for m in loop.messages)

    @pytest.mark.asyncio
    async def test_stream_success_is_ok(self, mock_sandbox_class, mock_async_openai,
                                        sample_history, sample_question):
        async def _response(*a, **kw):
            return _MockStreamResponse([_make_stream_chunk("Answer.", "", "stop")])
        mock_async_openai.chat.completions.create = AsyncMock(side_effect=_response)
        loop = _loop(sample_history, sample_question, mock_async_openai)
        c = _complete(_sse_events([e async for e in loop.run_stream()]))
        assert c["ok"] is True and c["error"] is None
        assert "history" in c  # connection-bound callers keep it by default

    @pytest.mark.asyncio
    async def test_detached_runs_omit_history(self, mock_sandbox_class, mock_async_openai,
                                              sample_history, sample_question):
        async def _response(*a, **kw):
            return _MockStreamResponse([_make_stream_chunk("Answer.", "", "stop")])
        mock_async_openai.chat.completions.create = AsyncMock(side_effect=_response)
        loop = _loop(sample_history, sample_question, mock_async_openai, include_history=False)
        c = _complete(_sse_events([e async for e in loop.run_stream()]))
        assert "history" not in c

    @pytest.mark.asyncio
    async def test_nonstream_failure_does_not_become_the_answer(
            self, mock_sandbox_class, mock_async_openai, sample_history, sample_question):
        mock_async_openai.chat.completions.create = AsyncMock(side_effect=RuntimeError("rate limited"))
        loop = _loop(sample_history, sample_question, mock_async_openai)
        result = await loop.run_nonstream()
        assert result["ok"] is False
        assert "rate limited" in result["error"]
        assert "rate limited" not in result["answer"]


# ── Context-window compaction ────────────────────────────────────────────
#
# Compaction itself (split rules, note shape, trim fallback, the meter) is
# covered by tests/test_context_compaction.py; here it is only the AgentLoop
# wiring: WHEN it fires, that it never touches the environment, and the
# context-length-400 recovery path.

def _tool_msg(n_chars, i=0):
    return {"role": "tool", "tool_call_id": f"c{i}", "content": "x" * n_chars}


def _round(i, out="x" * 50):
    """One assistant+tool round (a compaction boundary)."""
    return [
        {"role": "assistant", "content": f"step {i}", "tool_calls": [
            {"id": f"c{i}", "type": "function",
             "function": {"name": "execute_bash", "arguments": json.dumps({"command": f"echo {i}"})}}]},
        {"role": "tool", "tool_call_id": f"c{i}", "content": out},
    ]


class TestCompactionWiring:
    def _loop_with_rounds(self, sample_history, sample_question, monkeypatch, n=6):
        monkeypatch.setattr(cc.SETTINGS, "min_gain_tokens", 0)
        loop = AgentLoop(user_question=sample_question, history=sample_history,
                         model_name=config.model_name)
        _patch_ctx(loop)
        for i in range(1, n + 1):
            loop.messages += _round(i)
        loop._turn_head_len = len(sample_history) + 1
        return loop

    @pytest.mark.asyncio
    async def test_below_threshold_nothing_happens(self, mock_sandbox_class, sample_history,
                                                   sample_question, monkeypatch):
        loop = self._loop_with_rounds(sample_history, sample_question, monkeypatch)
        summarize = AsyncMock()
        monkeypatch.setattr(cc, "summarize", summarize)
        before = json.dumps(loop.messages, default=str)
        assert await loop._maybe_compact() is None          # tiny context
        summarize.assert_not_called()
        assert json.dumps(loop.messages, default=str) == before

    @pytest.mark.asyncio
    async def test_over_threshold_folds_the_middle_once(self, mock_sandbox_class,
                                                        sample_history, sample_question,
                                                        monkeypatch):
        loop = self._loop_with_rounds(sample_history, sample_question, monkeypatch)
        monkeypatch.setattr(cc, "summarize", AsyncMock(return_value="# 笔记\n" + "细节 " * 200))
        monkeypatch.setattr(loop.ctx_meter, "needs_compaction", lambda msgs: True)

        head = [dict(m) for m in loop.messages[:loop._turn_head_len]]
        tail = loop.messages[-2:]
        res = await loop._maybe_compact()

        assert res["mode"] == "summary" and loop.compactions == 1
        # head and the newest round are byte-identical; the middle became one note
        assert loop.messages[:loop._turn_head_len] == head
        assert loop.messages[-2:] == tail
        assert loop.messages[loop._turn_head_len]["role"] == "user"
        assert "[上下文压缩]" in loop.messages[loop._turn_head_len]["content"]
        # The meter is re-anchored so the next round does not re-trigger blindly
        assert loop.ctx_meter.last_prompt_tokens == 0
        assert loop.compaction_log and "note" not in loop.compaction_log[0]

    @pytest.mark.asyncio
    async def test_compaction_never_touches_the_environment(self, mock_sandbox_class,
                                                            sample_history, sample_question,
                                                            monkeypatch):
        """The whole point: the brain is compressed, the world is not."""
        loop = self._loop_with_rounds(sample_history, sample_question, monkeypatch)
        monkeypatch.setattr(cc, "summarize", AsyncMock(return_value="# 笔记\n" + "细节 " * 200))
        monkeypatch.setattr(loop.ctx_meter, "needs_compaction", lambda msgs: True)
        await loop._maybe_compact()
        # Reading the environment for the note is fine; SETTING IT UP is not.
        loop.ctx.initialize_workspace.assert_not_awaited()
        loop.ctx.restore_prior_files.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_image_budget_is_rebuilt_after_compaction(self, mock_sandbox_class,
                                                            sample_history, sample_question,
                                                            monkeypatch):
        """Images that left the message list no longer cost anything."""
        loop = self._loop_with_rounds(sample_history, sample_question, monkeypatch)
        loop.messages += [
            {"role": "assistant", "content": "see", "tool_calls": [
                {"id": "cimg", "type": "function",
                 "function": {"name": "execute_bash", "arguments": '{"command":"dra-look a.png"}'}}]},
            {"role": "tool", "tool_call_id": "cimg", "content": [
                {"type": "text", "text": "x" * 5000},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}}]},
        ]
        loop.messages += _round(99)
        # Keep only the newest round verbatim, so the image round lands in the
        # middle (that is the part a trim rewrites).
        monkeypatch.setattr(cc.SETTINGS, "keep_recent_rounds", 1)
        # the image is tracked by the window (as dra-look would have done)
        img = next(m["content"][1] for m in loop.messages
                   if isinstance(m, dict) and m.get("tool_call_id") == "cimg")
        assert loop.vision.admit(img, "a.png", loop.messages)[0]
        monkeypatch.setattr(loop.ctx_meter, "needs_compaction", lambda msgs: True)
        monkeypatch.setattr(cc, "summarize", AsyncMock(side_effect=RuntimeError("down")))
        res = await loop._maybe_compact()          # trim mode: drops the old image
        assert res["mode"] == "trim"
        # The trimmed image no longer occupies the window.
        assert loop.vision.count == 0 and loop.vision.bytes == 0


class TestContextOverflowRecovery:
    def test_error_detection(self):
        assert is_context_length_error(Exception(
            "This model's maximum context length is 1000000 tokens. However, you requested 1200000"))
        assert not is_context_length_error(Exception("rate limit exceeded"))

    @pytest.mark.asyncio
    async def test_overflow_compacts_and_retries_instead_of_failing(
            self, mock_sandbox_class, mock_async_openai, sample_history, sample_question,
            monkeypatch):
        monkeypatch.setattr(cc.SETTINGS, "min_gain_tokens", 0)
        monkeypatch.setattr(cc, "summarize", AsyncMock(side_effect=RuntimeError("too big")))
        calls = [0]

        async def _response(*a, **kw):
            calls[0] += 1
            if calls[0] == 1:
                return _MockStreamResponse([_make_tool_call_stream_chunk("cat big", "tool_calls")])
            if calls[0] == 2:
                raise RuntimeError("This model's maximum context length is 1000000 tokens")
            return _MockStreamResponse([_make_stream_chunk("Recovered.", "", "stop")])

        mock_async_openai.chat.completions.create = AsyncMock(side_effect=_response)
        loop = _loop(sample_history, sample_question, mock_async_openai)
        for i in range(1, 7):
            loop.messages += _round(i, out="y" * 5000)
        c = _complete(_sse_events([e async for e in loop.run_stream()]))
        assert c["ok"] is True
        assert c["answer"] == "Recovered."
        # The recovery ran the deterministic trim (the summary call was down)
        assert any(m.get("type") == "compaction" for m in c["segments"])
        assert loop.compactions == 1

    @pytest.mark.asyncio
    async def test_persistent_overflow_goes_to_final_round_then_fails(
            self, mock_sandbox_class, mock_async_openai, sample_history, sample_question):
        mock_async_openai.chat.completions.create = AsyncMock(
            side_effect=RuntimeError("maximum context length exceeded"))
        loop = _loop(sample_history, sample_question, mock_async_openai)
        result = await loop.run_nonstream()
        assert result["ok"] is False
        kwargs = mock_async_openai.chat.completions.create.await_args_list[-1].kwargs
        assert kwargs.get("tool_choice") == "none"  # the summary round was attempted
