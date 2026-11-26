"""Retrying a model round: which failures, how long, and what a retry leaves behind."""

import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import openai
import pytest

from agent import agent_loop
from agent.agent_loop import AgentLoop
from core.config import config
from shared.model_retry import DELAYS, RetryBudget, StreamCutOff, retry_reason
from tests.test_agent_loop import (
    _make_stream_chunk,
    _make_tool_call_stream_chunk,
    _MockStreamResponse,
    _patch_ctx,
    _setup_nonstream_response,
    _sse_events,
)

REQUEST = httpx.Request("POST", "https://model.test/v1/chat/completions")


def _status_error(status, headers=None, cls=openai.APIStatusError):
    return cls("boom", response=httpx.Response(status, request=REQUEST, headers=headers or {}), body=None)


class _BreakingStream(_MockStreamResponse):
    """Yields its chunks, then fails the way a dropped connection does."""

    def __init__(self, chunks, error):
        super().__init__(chunks)
        self._error = error

    async def __anext__(self):
        if self._pos >= len(self._chunks):
            raise self._error
        return await super().__anext__()


def _final():
    return _MockStreamResponse([_make_stream_chunk("Final.", finish_reason="stop")])


def _scripted(mock_client, script):
    """Each model call plays the next item: an exception to raise, or a response."""
    plays = iter(script)

    async def _create(**kwargs):
        item = next(plays)
        if isinstance(item, Exception):
            raise item
        return item

    mock_client.chat.completions.create = AsyncMock(side_effect=_create)
    return mock_client.chat.completions.create


@pytest.fixture
def waits(monkeypatch):
    """Retries on, and their waits recorded instead of slept through."""
    monkeypatch.setattr(config, "model_retry_max_wait", 300)
    slept = []

    async def _sleep(seconds, *a, **kw):
        slept.append(seconds)

    monkeypatch.setattr(agent_loop.asyncio, "sleep", _sleep)
    return slept


def _loop(client, history, question):
    loop = AgentLoop(user_question=question, history=history,
                     model_name=config.model_name, max_tool_calls=5)
    loop.aclient = client
    _patch_ctx(loop)
    loop.execute_tool = AsyncMock(return_value=json.dumps(
        {"exit_code": 0, "stdout": "out", "stderr": ""}))
    return loop


async def _run(loop):
    return _sse_events([e async for e in loop.run_stream()])


def _types(events):
    return [e["type"] for e in events]


def _complete(events):
    return next(e for e in events if e["type"] == "complete")


# ── What is worth retrying ───────────────────────────────────────────────

class TestRetryReason:
    @pytest.mark.parametrize("error,reason", [
        (openai.APIConnectionError(request=REQUEST), "connection"),
        (openai.APITimeoutError(request=REQUEST), "timeout"),
        (httpx.ReadTimeout("idle"), "timeout"),
        (httpx.ReadError("reset"), "connection"),
        (httpx.RemoteProtocolError("peer closed connection"), "connection"),
        (ConnectionResetError(), "connection"),
        (TimeoutError(), "timeout"),
        (asyncio.TimeoutError(), "timeout"),
        (StreamCutOff("cut"), "stream_cut"),
        (_status_error(429), "rate_limit"),
        (_status_error(408), "timeout"),
        (_status_error(409), "server_error"),
        (_status_error(500), "server_error"),
        (_status_error(503), "server_error"),
        (openai.APIError("Server overloaded, try again", REQUEST, body=None), "server_error"),
    ])
    def test_transient(self, error, reason):
        assert retry_reason(error) == reason

    @pytest.mark.parametrize("error", [
        _status_error(400),
        _status_error(401),
        _status_error(402),
        _status_error(403),
        # The gateway's answer to a sub-agent that cannot reach it (seen in its history).
        _status_error(404),
        _status_error(422),
        openai.APIError("the model rejected this request", REQUEST, body=None),
        RuntimeError("a bug"),
        ValueError("a bug"),
    ])
    def test_permanent(self, error):
        assert retry_reason(error) is None


# ── How long ─────────────────────────────────────────────────────────────

class TestRetryBudget:
    def _budget(self, max_wait=300):
        self.now = 1000.0
        return RetryBudget(max_wait, clock=lambda: self.now)

    def test_delays_follow_the_schedule_then_repeat_the_last(self):
        b = self._budget(10_000)
        got = [b.next_delay(RuntimeError()) for _ in range(len(DELAYS) + 2)]
        assert got == [*DELAYS, DELAYS[-1], DELAYS[-1]]
        assert b.attempt == len(DELAYS) + 2

    def test_budget_counts_from_the_first_failure_including_failed_attempts(self):
        b = self._budget(100)
        assert b.next_delay(RuntimeError()) == DELAYS[0]
        self.now += 95  # a failed attempt can take long (an idle timeout)
        assert b.next_delay(RuntimeError()) == 5
        self.now += 5
        assert b.next_delay(RuntimeError()) is None

    def test_the_last_wait_is_cut_to_what_is_left(self):
        b = self._budget(100)
        b.next_delay(RuntimeError())
        self.now += 97
        assert b.next_delay(RuntimeError()) == 3

    def test_no_budget_means_no_retries(self):
        assert self._budget(0).next_delay(RuntimeError()) is None

    def test_reset_starts_a_new_outage(self):
        b = self._budget(100)
        b.next_delay(RuntimeError())
        self.now += 200
        b.reset()
        assert b.attempt == 0
        assert b.next_delay(RuntimeError()) == DELAYS[0]

    def test_retry_after_is_honoured(self):
        assert self._budget().next_delay(_status_error(429, {"retry-after": "40"})) == 40
        assert self._budget().next_delay(_status_error(429, {"retry-after-ms": "9000"})) == 9
        # Never sooner than the schedule, and a date form is ignored.
        assert self._budget().next_delay(_status_error(429, {"retry-after": "0"})) == DELAYS[0]
        assert self._budget().next_delay(
            _status_error(429, {"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"})) == DELAYS[0]

    def test_retry_after_past_the_budget_fails_now(self):
        assert self._budget().next_delay(_status_error(429, {"retry-after": "3600"})) is None


# ── The request itself ───────────────────────────────────────────────────

class TestModelRequest:
    @pytest.mark.asyncio
    async def test_sdk_retries_off_and_timeouts_per_kind(
            self, mock_async_openai, sample_history, sample_question):
        loop = _loop(mock_async_openai, sample_history, sample_question)

        await loop._model_request({"model": "m"}, stream=True)
        kw = mock_async_openai.with_options.call_args.kwargs
        assert kw["max_retries"] == 0
        assert kw["timeout"].read == config.model_stream_idle_timeout
        assert kw["timeout"].connect == config.model_connect_timeout

        await loop._model_request({"model": "m"})
        assert mock_async_openai.with_options.call_args.kwargs["timeout"].read == config.request_timeout

    def test_a_real_client_takes_these_options(self):
        client = openai.AsyncOpenAI(api_key="k", base_url="https://model.test/v1", timeout=1800)
        copy = client.with_options(max_retries=0, timeout=httpx.Timeout(180, connect=15))
        assert copy.max_retries == 0
        assert client.max_retries == openai.DEFAULT_MAX_RETRIES  # compaction keeps them


# ── Streaming turns ──────────────────────────────────────────────────────

class TestStreamRetry:
    @pytest.mark.asyncio
    async def test_failure_before_the_first_byte(
            self, mock_sandbox_class, mock_async_openai, sample_history, sample_question, waits):
        create = _scripted(mock_async_openai, [_status_error(503), _final()])
        events = await _run(_loop(mock_async_openai, sample_history, sample_question))

        assert create.await_count == 2
        retry = next(e for e in events if e["type"] == "model_retry")
        assert retry["attempt"] == 1
        assert retry["delay"] == DELAYS[0]
        assert retry["reason"] == "server_error"
        assert waits == [DELAYS[0]]
        assert _complete(events)["ok"] is True
        assert "error" not in _types(events)

    @pytest.mark.asyncio
    async def test_broken_stream_loses_nothing_and_keeps_nothing_of_the_attempt(
            self, mock_sandbox_class, mock_async_openai, sample_history, sample_question, waits):
        _scripted(mock_async_openai, [
            _BreakingStream([_make_stream_chunk("half an ans", "half a thou")],
                            httpx.RemoteProtocolError("peer closed connection")),
            _MockStreamResponse([_make_stream_chunk("Whole.", "Whole thought.", finish_reason="stop")]),
        ])
        events = await _run(_loop(mock_async_openai, sample_history, sample_question))

        # The client gets what it needs to take the attempt back, in order.
        types = _types(events)
        assert types.count("round_begin") == 2
        assert types.index("round_begin") < types.index("text") < types.index("model_retry")
        assert types.index("model_retry") < types.index("round_begin", types.index("model_retry"))

        done = _complete(events)
        assert done["ok"] is True
        assert done["answer"] == "Whole."
        assert done["think"] == "Whole thought."
        assert [s["content"] for s in done["segments"]] == ["Whole thought.", "Whole."]

    @pytest.mark.asyncio
    async def test_stream_ending_without_finish_reason_is_a_cut(
            self, mock_sandbox_class, mock_async_openai, sample_history, sample_question, waits):
        _scripted(mock_async_openai, [
            _MockStreamResponse([_make_stream_chunk("half")]),
            _final(),
        ])
        events = await _run(_loop(mock_async_openai, sample_history, sample_question))

        assert next(e for e in events if e["type"] == "model_retry")["reason"] == "stream_cut"
        assert _complete(events)["answer"] == "Final."

    @pytest.mark.asyncio
    async def test_a_cut_tool_call_never_runs(
            self, mock_sandbox_class, mock_async_openai, sample_history, sample_question, waits):
        _scripted(mock_async_openai, [
            _MockStreamResponse([_make_tool_call_stream_chunk("rm -rf half-a-comm")]),
            _final(),
        ])
        loop = _loop(mock_async_openai, sample_history, sample_question)
        events = await _run(loop)

        loop.execute_tool.assert_not_called()
        assert _complete(events)["ok"] is True

    @pytest.mark.asyncio
    async def test_finish_reason_stays_when_a_later_chunk_has_none(
            self, mock_sandbox_class, mock_async_openai, sample_history, sample_question, waits):
        create = _scripted(mock_async_openai, [_MockStreamResponse([
            _make_stream_chunk("Done.", finish_reason="stop"),
            _make_stream_chunk(""),
        ])])
        events = await _run(_loop(mock_async_openai, sample_history, sample_question))

        assert create.await_count == 1
        assert "model_retry" not in _types(events)

    @pytest.mark.asyncio
    async def test_permanent_error_fails_at_once(
            self, mock_sandbox_class, mock_async_openai, sample_history, sample_question, waits):
        create = _scripted(mock_async_openai, [_status_error(404)])
        events = await _run(_loop(mock_async_openai, sample_history, sample_question))

        assert create.await_count == 1
        assert waits == []
        assert "model_retry" not in _types(events)
        assert "error" in _types(events)
        assert _complete(events)["ok"] is False

    @pytest.mark.asyncio
    async def test_context_overflow_keeps_its_own_recovery(
            self, mock_sandbox_class, mock_async_openai, sample_history, sample_question, waits, monkeypatch):
        _scripted(mock_async_openai, [Exception("maximum context length exceeded"), _final()])
        loop = _loop(mock_async_openai, sample_history, sample_question)
        monkeypatch.setattr(loop, "_recover_context_overflow", AsyncMock(return_value=("retry", None)))
        events = await _run(loop)

        loop._recover_context_overflow.assert_awaited_once()
        assert "model_retry" not in _types(events)
        assert waits == []

    @pytest.mark.asyncio
    async def test_a_tool_failure_is_not_a_model_failure(
            self, mock_sandbox_class, mock_async_openai, sample_history, sample_question, waits):
        """An error past the model call may look just as transient (the sandbox
        and e2b speak httpx too), but going again would ask the model about a
        history it has already answered."""
        create = _scripted(mock_async_openai, [
            _MockStreamResponse([_make_tool_call_stream_chunk("ls", finish="tool_calls")]),
        ])
        loop = _loop(mock_async_openai, sample_history, sample_question)
        loop._read_todo_if_changed = AsyncMock(side_effect=httpx.ConnectError("sandbox unreachable"))
        events = await _run(loop)

        assert create.await_count == 1
        assert "model_retry" not in _types(events)
        assert _complete(events)["ok"] is False

    @pytest.mark.asyncio
    async def test_budget_gone_ends_the_turn_like_any_failure(
            self, mock_sandbox_class, mock_async_openai, sample_history, sample_question, monkeypatch):
        monkeypatch.setattr(config, "model_retry_max_wait", 100)
        now = [0.0]

        async def _sleep(seconds, *a, **kw):
            now[0] += seconds

        monkeypatch.setattr(agent_loop.asyncio, "sleep", _sleep)
        monkeypatch.setattr(agent_loop, "RetryBudget", lambda w: RetryBudget(w, clock=lambda: now[0]))
        mock_async_openai.chat.completions.create = AsyncMock(side_effect=_status_error(503))
        events = await _run(_loop(mock_async_openai, sample_history, sample_question))

        retried = [e for e in events if e["type"] == "model_retry"]
        assert sum(e["delay"] for e in retried) == 100
        assert mock_async_openai.chat.completions.create.await_count == len(retried) + 1
        assert "error" in _types(events)
        assert _complete(events)["ok"] is False

    @pytest.mark.asyncio
    async def test_each_outage_gets_its_own_budget(
            self, mock_sandbox_class, mock_async_openai, sample_history, sample_question, waits):
        _scripted(mock_async_openai, [
            _status_error(503),
            _MockStreamResponse([_make_tool_call_stream_chunk("ls", finish="tool_calls")]),
            _status_error(503),
            _final(),
        ])
        events = await _run(_loop(mock_async_openai, sample_history, sample_question))

        assert [e["attempt"] for e in events if e["type"] == "model_retry"] == [1, 1]
        assert waits == [DELAYS[0], DELAYS[0]]
        assert _complete(events)["ok"] is True

    @pytest.mark.asyncio
    async def test_stop_during_the_wait_ends_it_at_once(
            self, mock_sandbox_class, mock_async_openai, sample_history, sample_question, monkeypatch):
        monkeypatch.setattr(config, "model_retry_max_wait", 300)
        create = _scripted(mock_async_openai, [_status_error(503)])
        seen = []

        async def _consume():
            async for raw in _loop(mock_async_openai, sample_history, sample_question).run_stream():
                seen.extend(_sse_events([raw]))

        task = asyncio.create_task(_consume())
        for _ in range(200):
            if any(e["type"] == "model_retry" for e in seen):
                break
            await asyncio.sleep(0.01)
        assert any(e["type"] == "model_retry" for e in seen)

        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=1)
        assert task in done and task.cancelled()
        assert create.await_count == 1


# ── Non-streaming turns ──────────────────────────────────────────────────

class TestNonStreamRetry:
    @pytest.mark.asyncio
    async def test_transient_failure_is_retried(
            self, mock_sandbox_class, mock_async_openai, sample_history, sample_question, waits):
        _setup_nonstream_response(mock_async_openai, "Final answer.")
        good = await mock_async_openai.chat.completions.create()
        create = _scripted(mock_async_openai, [openai.APIConnectionError(request=REQUEST), good])
        result = await _loop(mock_async_openai, sample_history, sample_question).run_nonstream()

        assert create.await_count == 2
        assert waits == [DELAYS[0]]
        assert result["ok"] is True
        assert result["answer"] == "Final answer."

    @pytest.mark.asyncio
    async def test_permanent_failure_is_not(
            self, mock_sandbox_class, mock_async_openai, sample_history, sample_question, waits):
        create = _scripted(mock_async_openai, [_status_error(401)])
        result = await _loop(mock_async_openai, sample_history, sample_question).run_nonstream()

        assert create.await_count == 1
        assert waits == []
        assert result["ok"] is False


def test_retries_off_in_this_suite_unless_a_test_asks():
    assert config.model_retry_max_wait == 0
