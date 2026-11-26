"""Tests for AgentLoop — unified streaming and non-streaming execution."""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent.agent_loop import AgentLoop
from core import config as _config
from core.config import config
from tests.conftest import _make_mock_msg

# ── Helpers ──────────────────────────────────────────────────────────────

def _make_stream_chunk(content="", reasoning="", finish_reason=None):
    """Create a minimal mock stream chunk."""
    chunk = MagicMock()
    choice = MagicMock()
    delta = MagicMock()
    delta.content = content
    delta.reasoning_content = reasoning
    delta.tool_calls = None
    choice.delta = delta
    choice.finish_reason = finish_reason
    chunk.choices = [choice]
    return chunk


class _MockStreamResponse:
    """Async-iterable mock response yielding stream chunks."""

    def __init__(self, chunks):
        self._chunks = list(chunks)

    def __aiter__(self):
        self._pos = 0
        return self

    async def __anext__(self):
        if self._pos >= len(self._chunks):
            raise StopAsyncIteration
        c = self._chunks[self._pos]
        self._pos += 1
        return c


def _setup_stream_response(mock_client, text_chunks=None, reasoning_chunks=None):
    """Mock a streaming response with optional text and reasoning chunks."""
    if text_chunks is None:
        text_chunks = ["Hello world."]
    if reasoning_chunks is None:
        reasoning_chunks = []

    chunks = []
    max_len = max(len(text_chunks), len(reasoning_chunks))
    for i in range(max_len):
        txt = text_chunks[i] if i < len(text_chunks) else ""
        rsn = reasoning_chunks[i] if i < len(reasoning_chunks) else ""
        finish = "stop" if i == max_len - 1 else None
        chunks.append(_make_stream_chunk(txt, rsn, finish))

    async def _response(*args, **kwargs):
        return _MockStreamResponse(chunks)

    mock_client.chat.completions.create = AsyncMock(side_effect=_response)


def _setup_nonstream_response(mock_client, content_text="Final answer."):
    """Configure mock AsyncOpenAI to return a simple text response (no tool calls)."""
    msg = _make_mock_msg(role="assistant", content=content_text)

    async def _response(*args, **kwargs):
        resp = MagicMock()
        choice = MagicMock()
        choice.message = msg
        resp.choices = [choice]
        return resp

    mock_client.chat.completions.create = AsyncMock(side_effect=_response)


def _setup_tool_call_cycle(mock_client, bash_cmd="dra-search 'test'",
                            final_answer="Search results analyzed."):
    """First call returns a tool call, second call returns final answer."""
    call_count = [0]

    async def _response(*args, **kwargs):
        call_count[0] += 1
        if call_count[0] == 1:
            tc = MagicMock()
            tc.id = "call_001"
            tc.type = "function"
            tc.function.name = "execute_bash"
            tc.function.arguments = json.dumps({"command": bash_cmd})
            msg = _make_mock_msg(role="assistant", content=None, tool_calls=[tc])
        else:
            msg = _make_mock_msg(role="assistant", content=final_answer)
        resp = MagicMock()
        choice = MagicMock()
        choice.message = msg
        resp.choices = [choice]
        return resp

    mock_client.chat.completions.create = AsyncMock(side_effect=_response)


def _patch_ctx(loop):
    """Replace sandbox methods with mocks so no real sandbox is needed."""
    loop.ctx.ensure_sandbox = AsyncMock()
    loop.ctx.initialize_workspace = AsyncMock()
    loop.ctx.restore_prior_files = AsyncMock()
    loop.ctx.cleanup = AsyncMock()  # cleanup is async (kill() runs via to_thread)
    loop.ctx._sandbox_envs = {}


# ── Non-Streaming Tests ──────────────────────────────────────────────────

class TestAgentLoopNonStream:
    @pytest.mark.asyncio
    async def test_simple_answer_no_tools(self, mock_sandbox_class, mock_async_openai,
                                           sample_history, sample_question):
        """Agent loop completes with a direct text answer (no tool calls)."""
        _setup_nonstream_response(mock_async_openai, "Quantum computing uses qubits.")

        loop = AgentLoop(
            user_question=sample_question, history=sample_history,
            model_name=_config.config.model_name, max_tool_calls=5,
        )
        loop.aclient = mock_async_openai
        _patch_ctx(loop)

        result = await loop.run_nonstream()

        assert result["answer"] == "Quantum computing uses qubits."
        assert result["search_count"] == 0
        assert result["question"] == sample_question
        assert "processing_time" in result

    @pytest.mark.asyncio
    async def test_tool_call_cycle(self, mock_sandbox_class, mock_async_openai,
                                    sample_history, sample_question):
        """Agent makes a tool call, receives result, then gives final answer."""
        _setup_tool_call_cycle(
            mock_async_openai,
            bash_cmd="dra-search 'quantum computing' --max-results 3",
            final_answer="Based on search results, quantum computing is..."
        )

        loop = AgentLoop(
            user_question=sample_question, history=sample_history,
            model_name=_config.config.model_name, max_tool_calls=5,
        )
        loop.aclient = mock_async_openai
        _patch_ctx(loop)
        loop.execute_tool = AsyncMock(return_value=json.dumps({
            "exit_code": 0, "stdout": "Search result 1\nSearch result 2",
            "stderr": "",
        }))

        result = await loop.run_nonstream()

        assert result["search_count"] == 1
        assert "quantum computing" in result["answer"]
        loop.execute_tool.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_max_tool_calls_runs_final_summary_round(self, mock_sandbox_class,
                                                            mock_async_openai,
                                                            sample_history, sample_question):
        """Hitting the tool budget must still deliver the summarization request.

        Regression: the old `while search_count < max_tool_calls` loop exited
        before the appended summary request was ever sent to the model, so the
        user got the last narration instead of a summary.
        """
        _setup_tool_call_cycle(
            mock_async_openai, bash_cmd="ls", final_answer="Summary of findings."
        )
        loop = AgentLoop(
            user_question=sample_question, history=sample_history,
            max_tool_calls=1,
        )
        loop.aclient = mock_async_openai
        _patch_ctx(loop)
        loop.execute_tool = AsyncMock(return_value=json.dumps({
            "exit_code": 0, "stdout": "", "stderr": "",
        }))

        result = await loop.run_nonstream()

        # The summary round actually ran and produced the final answer
        assert result["answer"] == "Summary of findings."
        assert result["search_count"] == 1
        # The limit message reached the conversation…
        limit_msgs = [m for m in loop.messages
                      if isinstance(m, dict) and m.get("role") == "user"
                      and "上限" in (m.get("content") or "")]
        assert len(limit_msgs) == 1
        # …and the final round barred further tool calls
        final_call_kwargs = mock_async_openai.chat.completions.create.await_args_list[-1].kwargs
        assert final_call_kwargs.get("tool_choice") == "none"

    @pytest.mark.asyncio
    async def test_reasoning_effort_reaches_api(self, effort_model, monkeypatch, mock_sandbox_class,
                                                 mock_async_openai,
                                                 sample_history, sample_question):
        """The user-selected reasoning depth must reach the model call as the
        top-level reasoning_effort parameter ."""
        _setup_nonstream_response(mock_async_openai, "ok")
        # a model with the reasoning_effort knob, whatever the profile
        monkeypatch.setattr("agent.agent_loop.get_async_client", lambda m: mock_async_openai)
        loop = AgentLoop(
            user_question=sample_question, history=sample_history,
            model_name=effort_model, max_tool_calls=5,
            reasoning_effort="low",
        )
        loop.aclient = mock_async_openai
        _patch_ctx(loop)
        await loop.run_nonstream()
        assert mock_async_openai.chat.completions.create.call_count >= 1
        assert mock_async_openai.chat.completions.create.call_args.kwargs.get(
            "reasoning_effort") == "low"

    @pytest.mark.asyncio
    async def test_default_reasoning_effort_is_medium(self, effort_model, monkeypatch, mock_sandbox_class,
                                                       mock_async_openai,
                                                       sample_history, sample_question):
        """No explicit effort → the model's default (medium), never omitted:
        a server's own default may be the slowest level."""
        _setup_nonstream_response(mock_async_openai, "ok")
        # a model with the reasoning_effort knob, whatever the profile
        monkeypatch.setattr("agent.agent_loop.get_async_client", lambda m: mock_async_openai)
        loop = AgentLoop(
            user_question=sample_question, history=sample_history,
            model_name=effort_model, max_tool_calls=5,
        )
        loop.aclient = mock_async_openai
        _patch_ctx(loop)
        await loop.run_nonstream()
        assert mock_async_openai.chat.completions.create.call_args.kwargs.get(
            "reasoning_effort") == "medium"


class TestAgentLoopStream:
    @pytest.mark.asyncio
    async def test_stream_yields_events(self, mock_sandbox_class, mock_async_openai,
                                         sample_history, sample_question):
        """Streaming loop should yield typed SSE events and final [DONE]."""
        _setup_stream_response(mock_async_openai, text_chunks=["Hello", " world."])

        loop = AgentLoop(
            user_question=sample_question, history=sample_history,
            model_name=_config.config.model_name, max_tool_calls=5,
        )
        loop.aclient = mock_async_openai
        _patch_ctx(loop)

        events = []
        async for event in loop.run_stream():
            events.append(event)

        assert len(events) >= 3  # text events + complete + [DONE]
        assert events[-1] == "data: [DONE]\n\n"

        # Verify typed events
        text_events = [e for e in events if '"type": "text"' in e]
        assert len(text_events) >= 2

        complete_events = [e for e in events if '"type": "complete"' in e]
        assert len(complete_events) == 1
        complete_payload = json.loads(complete_events[0][6:].strip())
        assert complete_payload["type"] == "complete"
        assert "segments" in complete_payload
        assert isinstance(complete_payload["segments"], list)

    @pytest.mark.asyncio
    async def test_stream_collects_files(self, mock_sandbox_class, mock_async_openai,
                                          sample_history, sample_question):
        """Files collected during stream appear in the complete event."""
        _setup_stream_response(mock_async_openai, text_chunks=["Done with files."])

        loop = AgentLoop(
            user_question=sample_question, history=sample_history,
            model_name=_config.config.model_name, max_tool_calls=5,
        )
        loop.aclient = mock_async_openai
        _patch_ctx(loop)
        loop.files_url = {"outputs/report.md": "https://oss.example.com/report.md"}

        events = []
        async for event in loop.run_stream():
            events.append(event)

        complete_event = events[-2]
        assert "report.md" in complete_event

    @pytest.mark.asyncio
    async def test_stream_with_thinking(self, mock_sandbox_class, mock_async_openai,
                                         sample_history, sample_question):
        """Thinking chunks are emitted as 'thinking' type events."""
        _setup_stream_response(mock_async_openai,
                              text_chunks=["Answer."],
                              reasoning_chunks=["Let me think..."])

        loop = AgentLoop(
            user_question=sample_question, history=sample_history,
            model_name=_config.config.model_name, max_tool_calls=5,
        )
        loop.aclient = mock_async_openai
        _patch_ctx(loop)

        events = []
        async for event in loop.run_stream():
            events.append(event)

        thinking_events = [e for e in events if '"type": "thinking"' in e]
        assert len(thinking_events) >= 1

        complete_payload = json.loads(events[-2][6:].strip())
        segments = complete_payload.get("segments", [])
        think_segs = [s for s in segments if s["type"] == "think"]
        assert len(think_segs) >= 1
        assert "Let me think..." in think_segs[0]["content"]


class TestSandboxContextManager:
    """Priority 4: Verify SharedSandboxContext cleanup via __aexit__."""

    @pytest.mark.asyncio
    async def test_cleanup_called_on_success(self, mock_sandbox_class, mock_async_openai,
                                              sample_history, sample_question):
        """cleanup() is called when agent loop completes successfully."""
        _setup_nonstream_response(mock_async_openai, "All good.")

        loop = AgentLoop(
            user_question=sample_question, history=sample_history,
            model_name=_config.config.model_name,
        )
        loop.aclient = mock_async_openai
        _patch_ctx(loop)

        await loop.run_nonstream()
        loop.ctx.cleanup.assert_called_once()

    @pytest.mark.asyncio
    async def test_cleanup_called_on_exception(self, mock_sandbox_class, mock_async_openai,
                                                sample_history, sample_question):
        """cleanup() is called even when the agent loop encounters an error."""
        loop = AgentLoop(
            user_question=sample_question, history=sample_history,
            model_name=_config.config.model_name,
        )
        loop.aclient = mock_async_openai
        loop.prepare = AsyncMock(side_effect=RuntimeError("Sandbox creation failed"))
        loop.ctx.cleanup = AsyncMock()

        with pytest.raises(RuntimeError, match="Sandbox creation failed"):
            await loop.run_nonstream()

        loop.ctx.cleanup.assert_called_once()


# ── Plan (TODO.md) surfacing ─────────────────────────────────────────────

def _make_tool_call_stream_chunk(command, finish=None):
    """Stream chunk carrying a single execute_bash tool call delta."""
    chunk = MagicMock()
    choice = MagicMock()
    delta = MagicMock()
    delta.content = ""
    delta.reasoning_content = ""
    tc = MagicMock()
    tc.index = 0
    tc.id = "call_001"
    tc.function.name = "execute_bash"
    tc.function.arguments = json.dumps({"command": command})
    delta.tool_calls = [tc]
    choice.delta = delta
    choice.finish_reason = finish
    chunk.choices = [choice]
    return chunk


def _sse_events(raw_events):
    """Parse yielded SSE strings into dicts (skipping [DONE])."""
    out = []
    for ev in raw_events:
        if not ev.startswith("data: "):
            continue
        body = ev[6:].strip()
        if body == "[DONE]":
            continue
        out.append(json.loads(body))
    return out


class TestPlanSurfacing:
    @pytest.mark.asyncio
    async def test_read_todo_if_changed_detects_changes(self, mock_sandbox_class,
                                                         mock_async_openai,
                                                         sample_history, sample_question):
        """Returns content on first read and on change; None when unchanged or failing."""
        loop = AgentLoop(
            user_question=sample_question, history=sample_history,
            model_name=_config.config.model_name,
        )
        sbx = MagicMock()
        sbx.commands.run.return_value = MagicMock(stdout="- [ ] step one")
        loop.ctx.ensure_sandbox = AsyncMock(return_value=sbx)

        assert await loop._read_todo_if_changed() == "- [ ] step one"
        assert loop._todo_dirty is True
        # Same content again → no update
        assert await loop._read_todo_if_changed() is None
        # Changed content → update
        sbx.commands.run.return_value = MagicMock(stdout="- [x] step one")
        assert await loop._read_todo_if_changed() == "- [x] step one"
        # cat fails (e.g. TODO.md missing → e2b raises) → treated as no plan
        sbx.commands.run.side_effect = RuntimeError("exit 1")
        assert await loop._read_todo_if_changed() is None

    @pytest.mark.asyncio
    async def test_prime_todo_baseline_suppresses_init_template(
            self, mock_sandbox_class, mock_async_openai,
            sample_history, sample_question):
        """The workspace init template must not surface as a plan update."""
        loop = AgentLoop(
            user_question=sample_question, history=sample_history,
            model_name=_config.config.model_name,
        )
        sbx = MagicMock()
        sbx.commands.run.return_value = MagicMock(stdout="# Task Journal\n> Pending...")
        loop.ctx.ensure_sandbox = AsyncMock(return_value=sbx)

        await loop._prime_todo_baseline()
        # Unchanged template after a round → no plan_update, not dirty
        assert await loop._read_todo_if_changed() is None
        assert loop._todo_dirty is False

    @pytest.mark.asyncio
    async def test_stream_emits_plan_update_and_persists_plan_segment(
            self, mock_sandbox_class, mock_async_openai,
            sample_history, sample_question):
        """A tool round with a TODO.md yields plan_update and a plan segment on complete."""
        call_count = [0]

        async def _response(*args, **kwargs):
            call_count[0] += 1
            if call_count[0] == 1:
                return _MockStreamResponse(
                    [_make_tool_call_stream_chunk("echo hi", finish="tool_calls")])
            return _MockStreamResponse([_make_stream_chunk("Done.", finish_reason="stop")])

        mock_async_openai.chat.completions.create = AsyncMock(side_effect=_response)

        loop = AgentLoop(
            user_question=sample_question, history=sample_history,
            model_name=_config.config.model_name, max_tool_calls=5,
        )
        loop.aclient = mock_async_openai
        _patch_ctx(loop)
        loop.execute_tool = AsyncMock(return_value=json.dumps(
            {"exit_code": 0, "stdout": "hi", "stderr": ""}))
        sbx = MagicMock()
        # First read primes the baseline (init template, not emitted); the
        # post-round read sees the agent's edit and emits it.
        sbx.commands.run.side_effect = [
            MagicMock(stdout="# Task Journal\n> Pending..."),
            MagicMock(stdout="- [x] collect\n- [ ] analyze"),
        ]
        loop.ctx.ensure_sandbox = AsyncMock(return_value=sbx)

        events = _sse_events([ev async for ev in loop.run_stream()])

        plan_events = [e for e in events if e["type"] == "plan_update"]
        assert len(plan_events) == 1
        assert plan_events[0]["content"] == "- [x] collect\n- [ ] analyze"

        complete = [e for e in events if e["type"] == "complete"]
        assert len(complete) == 1
        plan_segments = [s for s in complete[0]["segments"] if s["type"] == "plan"]
        assert len(plan_segments) == 1
        assert plan_segments[0]["content"] == "- [x] collect\n- [ ] analyze"


# ── Token usage accounting ───────────────────────────────────────────────

def _make_usage_chunk(usage_dict):
    """The final stream chunk when stream_options.include_usage is set:
    empty choices + a usage payload."""
    chunk = MagicMock()
    chunk.choices = []
    chunk.usage = usage_dict
    return chunk


ZERO_USAGE = {"prompt_tokens": 0, "completion_tokens": 0,
              "total_tokens": 0, "cached_tokens": 0, "image_tokens": 0}


class TestTokenUsage:
    @pytest.mark.asyncio
    async def test_nonstream_accumulates_usage_across_rounds(self,
                                                             mock_sandbox_class,
                                                             mock_async_openai,
                                                             sample_history, sample_question):
        """usage from every model round is summed into result['token_usage']."""
        usages = iter([
            {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110,
             "prompt_cache_hit_tokens": 40},
            {"prompt_tokens": 250, "completion_tokens": 30, "total_tokens": 280,
             "prompt_tokens_details": None},
        ])
        call_count = [0]

        async def _response(*args, **kwargs):
            call_count[0] += 1
            if call_count[0] == 1:
                tc = MagicMock()
                tc.id = "call_001"
                tc.type = "function"
                tc.function.name = "execute_bash"
                tc.function.arguments = json.dumps({"command": "echo hi"})
                msg = _make_mock_msg(role="assistant", content=None, tool_calls=[tc])
            else:
                msg = _make_mock_msg(role="assistant", content="Done.")
            resp = MagicMock()
            choice = MagicMock()
            choice.message = msg
            resp.choices = [choice]
            resp.usage = next(usages)
            return resp

        mock_async_openai.chat.completions.create = AsyncMock(side_effect=_response)
        loop = AgentLoop(
            user_question=sample_question, history=sample_history,
            model_name=_config.config.model_name, max_tool_calls=5,
        )
        loop.aclient = mock_async_openai
        _patch_ctx(loop)
        loop.execute_tool = AsyncMock(return_value=json.dumps(
            {"exit_code": 0, "stdout": "hi", "stderr": ""}))

        result = await loop.run_nonstream()

        assert result["token_usage"] == {
            "prompt_tokens": 350, "completion_tokens": 40,
            "total_tokens": 390, "cached_tokens": 40, "image_tokens": 0,
        }

    @pytest.mark.asyncio
    async def test_stream_requests_usage_and_counts_final_chunk(self,
                                                                mock_sandbox_class,
                                                                mock_async_openai,
                                                                sample_history, sample_question):
        """The stream asks for include_usage, and the trailing usage-only chunk
        (empty choices) is counted without breaking the stream."""
        chunks = [
            _make_stream_chunk("Done.", finish_reason="stop"),
            _make_usage_chunk({"prompt_tokens": 42, "completion_tokens": 7,
                               "total_tokens": 49, "prompt_tokens_details": None}),
        ]

        async def _response(*args, **kwargs):
            return _MockStreamResponse(chunks)

        mock_async_openai.chat.completions.create = AsyncMock(side_effect=_response)
        loop = AgentLoop(
            user_question=sample_question, history=sample_history,
            model_name=_config.config.model_name, max_tool_calls=5,
        )
        loop.aclient = mock_async_openai
        _patch_ctx(loop)

        events = _sse_events([ev async for ev in loop.run_stream()])

        # The include_usage opt-in reached the API call
        assert mock_async_openai.chat.completions.create.call_args.kwargs.get(
            "stream_options") == {"include_usage": True}

        complete = [e for e in events if e["type"] == "complete"]
        assert len(complete) == 1
        assert complete[0]["token_usage"] == {
            "prompt_tokens": 42, "completion_tokens": 7,
            "total_tokens": 49, "cached_tokens": 0, "image_tokens": 0,
        }
        # The usage chunk carried no content and must not have leaked a segment
        answer_segs = [s for s in complete[0]["segments"] if s["type"] == "answer"]
        assert len(answer_segs) == 1
        assert answer_segs[0]["content"] == "Done."

    def test_accumulate_usage_tolerates_shapes(self, mock_sandbox_class, sample_history,
                                               sample_question):
        """Unrecognized usage shapes are dropped, never raised; both cached-token
        field spellings are honored."""
        loop = AgentLoop(
            user_question=sample_question, history=sample_history,
            model_name=_config.config.model_name,
        )

        # None / unknown objects / booleans — all no-ops
        loop._accumulate_usage(None)
        loop._accumulate_usage(MagicMock())
        loop._accumulate_usage({"prompt_tokens": True, "total_tokens": "many"})
        assert loop.token_usage == ZERO_USAGE

        # model_dump()-able object (pydantic style) with OpenAI-style details
        class _U:
            def model_dump(self):
                return {"prompt_tokens": 10, "completion_tokens": 2,
                        "total_tokens": 12,
                        "prompt_tokens_details": {"cached_tokens": 5}}
        loop._accumulate_usage(_U())

        # Dict with DeepSeek's own top-level cache-hit field
        loop._accumulate_usage({"prompt_tokens": 1, "completion_tokens": 1,
                                "total_tokens": 2, "prompt_cache_hit_tokens": 3})

        assert loop.token_usage == {
            "prompt_tokens": 11, "completion_tokens": 3,
            "total_tokens": 14, "cached_tokens": 8, "image_tokens": 0,
        }


class TestSubagentTokenBubbling:
    """Sub-agents run inside the sandbox and call the model API themselves, so
    their spend reaches the host only through the stderr usage marker."""

    def _loop(self, monkeypatch, stderr, sample_history, sample_question):
        from agent import agent_loop as al

        async def fake_bash(sbx, cmd, timeout=600, envs=None, **kw):
            return {"exit_code": 0, "stdout": "sub-agent result", "stderr": stderr}

        monkeypatch.setattr(al, "dispatch_bash", fake_bash)
        loop = AgentLoop(user_question=sample_question, history=sample_history,
                         model_name=_config.config.model_name)
        loop.ctx = MagicMock()
        loop.ctx.ensure_sandbox = AsyncMock()
        loop.ctx.sandbox_envs = {}
        return loop

    @pytest.mark.asyncio
    async def test_marker_folded_and_hidden_from_the_model(self, monkeypatch,
                                                           sample_history, sample_question):
        marker = json.dumps({"prompt_tokens": 50, "completion_tokens": 5,
                             "total_tokens": 55, "cached_tokens": 20,
                             "image_tokens": 384})
        loop = self._loop(monkeypatch, f"warming up\n__DRA_USAGE__ {marker}\n",
                          sample_history, sample_question)
        resp = json.loads(await loop.execute_tool("dra-subagent a --task x"))

        assert loop.token_usage == {
            "prompt_tokens": 50, "completion_tokens": 5, "total_tokens": 55,
            "cached_tokens": 20, "image_tokens": 384,
        }
        # The bookkeeping line never reaches the model context…
        assert "__DRA_USAGE__" not in resp["stderr"]
        # …but the sub-agent's real stderr does.
        assert "warming up" in resp["stderr"]

    @pytest.mark.asyncio
    async def test_parallel_subagents_sum(self, monkeypatch, sample_history, sample_question):
        one = json.dumps({"prompt_tokens": 10, "completion_tokens": 1,
                          "total_tokens": 11, "cached_tokens": 0, "image_tokens": 0})
        two = json.dumps({"prompt_tokens": 20, "completion_tokens": 2,
                          "total_tokens": 22, "cached_tokens": 5, "image_tokens": 0})
        loop = self._loop(monkeypatch,
                          f"__DRA_USAGE__ {one}\n__DRA_USAGE__ {two}\n",
                          sample_history, sample_question)
        await loop.execute_tool("dra-subagent a --task x & dra-subagent b --task y & wait")
        assert loop.token_usage["total_tokens"] == 33
        assert loop.token_usage["cached_tokens"] == 5

    @pytest.mark.asyncio
    async def test_marker_survives_stderr_truncation(self, monkeypatch, sample_history,
                                                     sample_question):
        """The marker is extracted before the stderr trim — a chatty sub-agent
        must not lose its token report to the truncation."""
        marker = json.dumps({"prompt_tokens": 7, "completion_tokens": 1,
                             "total_tokens": 8, "cached_tokens": 0, "image_tokens": 0})
        noise = "x" * (config.tool_stderr_max_length + 500)
        loop = self._loop(monkeypatch, f"{noise}\n__DRA_USAGE__ {marker}\n",
                          sample_history, sample_question)
        resp = json.loads(await loop.execute_tool("dra-subagent a --task x"))
        assert loop.token_usage["total_tokens"] == 8
        assert "...[truncated]" in resp["stderr"]

    @pytest.mark.asyncio
    async def test_malformed_marker_is_ignored(self, monkeypatch, sample_history,
                                               sample_question):
        loop = self._loop(monkeypatch, "__DRA_USAGE__ {not json}\n",
                          sample_history, sample_question)
        resp = json.loads(await loop.execute_tool("dra-subagent a --task x"))
        assert loop.token_usage == ZERO_USAGE
        # Unparseable → left alone rather than swallowed, so it stays debuggable
        assert "__DRA_USAGE__" in resp["stderr"]

    @pytest.mark.asyncio
    async def test_marker_on_stdout_is_also_folded(self, monkeypatch, sample_history,
                                                   sample_question):
        """`dra-subagent … 2>&1` moves the marker to stdout — still counted, and
        still stripped from what the model reads."""
        from agent import agent_loop as al
        marker = json.dumps({"prompt_tokens": 4, "completion_tokens": 1,
                             "total_tokens": 5, "cached_tokens": 0, "image_tokens": 0})

        async def fake_bash(sbx, cmd, timeout=600, envs=None, **kw):
            return {"exit_code": 0, "stdout": f"result text\n__DRA_USAGE__ {marker}\n",
                    "stderr": ""}

        monkeypatch.setattr(al, "dispatch_bash", fake_bash)
        loop = AgentLoop(user_question=sample_question, history=sample_history,
                         model_name=_config.config.model_name)
        loop.ctx = MagicMock()
        loop.ctx.ensure_sandbox = AsyncMock()
        loop.ctx.sandbox_envs = {}
        resp = json.loads(await loop.execute_tool("dra-subagent a --task x 2>&1"))
        assert loop.token_usage["total_tokens"] == 5
        assert "__DRA_USAGE__" not in resp["stdout"]
        assert "result text" in resp["stdout"]

    @pytest.mark.asyncio
    async def test_execute_tool_folds_subagent_usage(self, monkeypatch,
                                                      mock_sandbox_class,
                                                      mock_async_openai,
                                                      sample_history, sample_question):
        """dispatch_bash returns a sub-agent's token_usage; the main loop must
        fold it into the turn total (the sub-agent's rounds are invisible to
        the main loop's own usage capture otherwise)."""
        from agent import agent_loop as al
        _setup_tool_call_cycle(
            mock_async_openai, bash_cmd="echo hi", final_answer="Done.",
        )
        seen = {}

        async def fake_dispatch(sbx, bash_cmd, timeout=600, envs=None, **kw):
            seen["cmd"] = bash_cmd
            return {
                "exit_code": 0, "stdout": "ok", "stderr": "",
                "token_usage": {"prompt_tokens": 50, "completion_tokens": 5,
                                "total_tokens": 55, "cached_tokens": 20},
            }

        monkeypatch.setattr(al, "dispatch_bash", fake_dispatch)
        loop = AgentLoop(
            user_question=sample_question, history=sample_history,
            model_name=_config.config.model_name, max_tool_calls=5,
        )
        loop.aclient = mock_async_openai
        _patch_ctx(loop)

        result = await loop.run_nonstream()

        assert seen["cmd"] == "echo hi"
        # Main-loop rounds carry no mock usage (MagicMock → skipped), so the
        # total must be exactly the sub-agent's contribution.
        assert result["token_usage"] == {
            "prompt_tokens": 50, "completion_tokens": 5,
            "total_tokens": 55, "cached_tokens": 20, "image_tokens": 0,
        }
