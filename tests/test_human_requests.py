"""Unit tests for the run-level HumanRequestBroker."""

import asyncio

import pytest

from agent import human_requests as hr
from agent.human_requests import HumanRequestBroker, ask_result_text


async def _wait_pending(broker: HumanRequestBroker, timeout: float = 2.0):
    async def _poll():
        while broker.pending is None:
            await asyncio.sleep(0)
        return broker.pending

    return await asyncio.wait_for(_poll(), timeout)


class TestHumanRequestBroker:
    @pytest.mark.asyncio
    async def test_unavailable_when_not_available(self):
        b = HumanRequestBroker(available=False)
        r = await b.request("question", "Which?", timeout=0.1)
        assert r.status == "unavailable"
        assert b.pending is None

    @pytest.mark.asyncio
    async def test_answered(self):
        b = HumanRequestBroker(available=True)
        task = asyncio.ensure_future(
            b.request("question", "Which city?", options=["北京", "上海"], timeout=5))
        p = await _wait_pending(b)
        assert p["kind"] == "question"
        assert p["prompt"] == "Which city?"
        assert p["options"] == ("北京", "上海")
        assert "future" not in p
        assert b.changed.is_set()

        assert b.answer(p["request_id"], "answered", "上海") is True
        r = await asyncio.wait_for(task, 2)
        assert r.status == "answered"
        assert r.answer == "上海"
        assert r.waited >= 0
        assert b.pending is None

    @pytest.mark.asyncio
    async def test_skipped(self):
        b = HumanRequestBroker(available=True)
        task = asyncio.ensure_future(b.request("question", "Q?", timeout=5))
        p = await _wait_pending(b)
        assert b.answer(p["request_id"], "skipped") is True
        r = await asyncio.wait_for(task, 2)
        assert r.status == "skipped"
        assert r.answer == ""

    @pytest.mark.asyncio
    async def test_timeout(self):
        b = HumanRequestBroker(available=True)
        r = await asyncio.wait_for(b.request("question", "Q?", timeout=0.1), 2)
        assert r.status == "timeout"
        assert r.answer == ""
        assert b.pending is None
        assert b.changed.is_set()

    @pytest.mark.asyncio
    async def test_timeout_with_default_still_times_out(self):
        b = HumanRequestBroker(available=True)
        r = await asyncio.wait_for(
            b.request("question", "Q?", timeout=0.1, default="默认答案"), 2)
        assert r.status == "timeout"
        text = ask_result_text(r.status, r.answer, r.waited, "默认答案")
        assert "默认答案" in text
        assert "不要重复提问" in text

    @pytest.mark.asyncio
    async def test_busy(self):
        b = HumanRequestBroker(available=True)
        task = asyncio.ensure_future(b.request("question", "first", timeout=5))
        await _wait_pending(b)
        r2 = await b.request("question", "second", timeout=5)
        assert r2.status == "busy"
        p = b.pending
        assert b.answer(p["request_id"], "answered", "a") is True
        assert (await asyncio.wait_for(task, 2)).status == "answered"

    @pytest.mark.asyncio
    async def test_limit_per_kind(self, monkeypatch):
        monkeypatch.setattr(hr.config, "human_ask_max_per_turn", 1)
        b = HumanRequestBroker(available=True)
        task = asyncio.ensure_future(b.request("question", "first", timeout=5))
        p = await _wait_pending(b)
        b.answer(p["request_id"], "answered", "a")
        await asyncio.wait_for(task, 2)
        r2 = await b.request("question", "second", timeout=5)
        assert r2.status == "limit"

    @pytest.mark.asyncio
    async def test_desktop_and_question_share_slot_and_caps(self, monkeypatch):
        monkeypatch.setattr(hr.config, "computer_use_handoff_max_per_turn", 1)
        b = HumanRequestBroker(available=True)
        task = asyncio.ensure_future(b.request("desktop", "please log in", timeout=5))
        p = await _wait_pending(b)
        assert p["kind"] == "desktop"
        # A question cannot run concurrently even though its own cap is free.
        assert (await b.request("question", "Which?", timeout=5)).status == "busy"
        # Answer the desktop request, then the desktop cap is exhausted.
        assert b.answer(p["request_id"], "answered") is True
        await asyncio.wait_for(task, 2)
        assert (await b.request("desktop", "again", timeout=5)).status == "limit"

    @pytest.mark.asyncio
    async def test_stale_and_double_answer(self):
        b = HumanRequestBroker(available=True)
        task = asyncio.ensure_future(b.request("question", "Q?", timeout=5))
        p = await _wait_pending(b)
        assert b.answer("not-the-id", "answered", "x") is False
        assert b.answer(p["request_id"], "answered", "x") is True
        assert b.answer(p["request_id"], "answered", "y") is False
        r = await asyncio.wait_for(task, 2)
        assert r.answer == "x"

    @pytest.mark.asyncio
    async def test_cancel_pending(self):
        b = HumanRequestBroker(available=True)
        task = asyncio.ensure_future(b.request("question", "Q?", timeout=5))
        p = await _wait_pending(b)
        b.cancel_pending()
        r = await asyncio.wait_for(task, 2)
        assert r.status == "cancelled"
        assert b.pending is None
        assert b.answer(p["request_id"], "answered", "x") is False

    @pytest.mark.asyncio
    async def test_shutdown(self):
        b = HumanRequestBroker(available=True)
        task = asyncio.ensure_future(b.request("question", "Q?", timeout=5))
        await _wait_pending(b)
        b.shutdown()
        r = await asyncio.wait_for(task, 2)
        assert r.status == "cancelled"
        assert b.available is False
        assert (await b.request("question", "again", timeout=0.1)).status == "unavailable"

    @pytest.mark.asyncio
    async def test_extend_if(self):
        b = HumanRequestBroker(available=True)
        task = asyncio.ensure_future(
            b.request("desktop", "log in", timeout=0.05,
                      extend_if=lambda: True))
        p = await _wait_pending(b)
        # Past the original deadline, but the extension keeps it parked.
        await asyncio.sleep(0.12)
        assert b.pending is not None
        assert b.answer(p["request_id"], "answered") is True
        r = await asyncio.wait_for(task, 2)
        assert r.status == "answered"

    @pytest.mark.asyncio
    async def test_uuid_ids_and_caps(self, monkeypatch):
        monkeypatch.setattr(hr.config, "human_ask_max_options", 3)
        monkeypatch.setattr(hr.config, "human_ask_option_max_chars", 10)
        b = HumanRequestBroker(available=True)
        ids = []
        for _ in range(2):
            task = asyncio.ensure_future(
                b.request("question", "Q?",
                          options=["a" * 30, "", "a" * 30, "b", "c", "d"],
                          timeout=5))
            p = await _wait_pending(b)
            ids.append(p["request_id"])
            assert len(p["options"]) == 3       # capped
            assert len(p["options"][0]) <= 10   # truncated
            assert len(set(p["options"])) == len(p["options"])  # deduped
            b.answer(p["request_id"], "answered", "x")
            await asyncio.wait_for(task, 2)
        assert ids[0] != ids[1]

    @pytest.mark.asyncio
    async def test_empty_prompt_is_unavailable(self):
        b = HumanRequestBroker(available=True)
        assert (await b.request("question", "   ", timeout=1)).status == "unavailable"


class TestAskResultText:
    def test_answered(self):
        assert "用户回答：A" in ask_result_text("answered", "A")
        assert "不要重复提问" in ask_result_text("answered", "A")

    def test_empty_answer(self):
        assert "内容为空" in ask_result_text("answered", "")

    def test_skip_timeout_unavailable_limit_busy_cancelled(self):
        for status in ("skipped", "timeout", "unavailable", "limit"):
            text = ask_result_text(status)
            assert "不要重复" in text or "不要再次提问" in text
        assert "并发" in ask_result_text("busy")
        assert "取消" in ask_result_text("cancelled")
