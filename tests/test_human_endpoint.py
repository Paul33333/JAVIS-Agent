"""The generic human-answer endpoint (dra-ask / desktop hand-off)."""

import asyncio

import pytest
from fastapi import HTTPException

from core import run_registry
from routers import research
from tests.app_entry import entry as _main


@pytest.fixture(autouse=True)
def _clean_registry():
    run_registry._runs.clear()
    yield
    run_registry._runs.clear()


async def _pending(run, prompt="Which?", options=(), timeout=5):
    task = asyncio.ensure_future(
        run.human.request("question", prompt, options=options, timeout=timeout))
    while run.human.pending is None:
        await asyncio.sleep(0)
    return task, run.human.pending["request_id"]


class TestHumanAnswerEndpoint:
    @pytest.mark.asyncio
    async def test_answer_resolves_the_waiter(self, monkeypatch):
        mod = _main()

        async def owned(cid, current):
            return {}

        monkeypatch.setattr(research, "_owned_conversation", owned)
        run = run_registry.Run("c-human")
        run_registry._runs["c-human"] = run
        task, rid = await _pending(run)

        body = mod.HumanAnswerRequest(outcome="answered", answer="上海")
        res = await mod.human_answer_endpoint(
            "c-human", rid, body, ("api", "api"))
        assert res == {"ok": True}
        r = await asyncio.wait_for(task, 1)
        assert r.status == "answered" and r.answer == "上海"

        # The same id is stale now.
        res = await mod.human_answer_endpoint(
            "c-human", rid, body, ("api", "api"))
        assert res == {"ok": False}

    @pytest.mark.asyncio
    async def test_skipped(self, monkeypatch):
        mod = _main()

        async def owned(cid, current):
            return {}

        monkeypatch.setattr(research, "_owned_conversation", owned)
        run = run_registry.Run("c-human")
        run_registry._runs["c-human"] = run
        task, rid = await _pending(run)

        body = mod.HumanAnswerRequest(outcome="skipped")
        assert (await mod.human_answer_endpoint(
            "c-human", rid, body, ("api", "api"))) == {"ok": True}
        assert (await asyncio.wait_for(task, 1)).status == "skipped"

    @pytest.mark.asyncio
    async def test_invalid_outcome_422(self, monkeypatch):
        mod = _main()

        async def owned(cid, current):
            return {}

        monkeypatch.setattr(research, "_owned_conversation", owned)
        run = run_registry.Run("c-human")
        run_registry._runs["c-human"] = run
        with pytest.raises(HTTPException) as ei:
            await mod.human_answer_endpoint(
                "c-human", "x",
                mod.HumanAnswerRequest(outcome="maybe"), ("api", "api"))
        assert ei.value.status_code == 422

    @pytest.mark.asyncio
    async def test_missing_closed_or_done_run_is_ok_false(self, monkeypatch):
        mod = _main()

        async def owned(cid, current):
            return {}

        monkeypatch.setattr(research, "_owned_conversation", owned)
        body = mod.HumanAnswerRequest(outcome="answered", answer="x")
        assert (await mod.human_answer_endpoint(
            "no-run", "x", body, ("api", "api"))) == {"ok": False}

        run = run_registry.Run("c-human")
        run.closed = True
        run_registry._runs["c-human"] = run
        assert (await mod.human_answer_endpoint(
            "c-human", "x", body, ("api", "api"))) == {"ok": False}

    @pytest.mark.asyncio
    async def test_answer_is_truncated(self, monkeypatch):
        mod = _main()

        async def owned(cid, current):
            return {}

        monkeypatch.setattr(research, "_owned_conversation", owned)
        monkeypatch.setattr(research.config, "human_ask_answer_max_chars", 5)
        run = run_registry.Run("c-human")
        run_registry._runs["c-human"] = run
        task, rid = await _pending(run)

        body = mod.HumanAnswerRequest(outcome="answered", answer="abcdefghij")
        assert (await mod.human_answer_endpoint(
            "c-human", rid, body, ("api", "api"))) == {"ok": True}
        assert (await asyncio.wait_for(task, 1)).answer == "abcde"


class TestLegacyDesktopHandoff:
    """The old `/desktop/handoff` route keeps working for pages loaded before
    the `human_request` deploy, but is kind-scoped to desktop requests."""

    @staticmethod
    async def _pending_kind(run, kind="desktop"):
        task = asyncio.ensure_future(
            run.human.request(kind, "log in" if kind == "desktop" else "Q?",
                              timeout=5))
        while run.human.pending is None:
            await asyncio.sleep(0)
        return task, run.human.pending["request_id"]

    @pytest.mark.asyncio
    async def test_done_maps_to_answered(self, monkeypatch):
        mod = _main()

        async def owned(cid, current):
            return {}

        monkeypatch.setattr(research, "_owned_conversation", owned)
        run = run_registry.Run("c-human")
        run_registry._runs["c-human"] = run
        task, _rid = await self._pending_kind(run)

        res = await mod.desktop_handoff_endpoint(
            "c-human", mod.HandoffAnswer(outcome="done"), ("api", "api"))
        assert res == {"ok": True}
        r = await asyncio.wait_for(task, 1)
        assert r.status == "answered"

    @pytest.mark.asyncio
    async def test_skipped_maps_to_skipped(self, monkeypatch):
        mod = _main()

        async def owned(cid, current):
            return {}

        monkeypatch.setattr(research, "_owned_conversation", owned)
        run = run_registry.Run("c-human")
        run_registry._runs["c-human"] = run
        task, _rid = await self._pending_kind(run)

        assert (await mod.desktop_handoff_endpoint(
            "c-human", mod.HandoffAnswer(outcome="skipped"),
            ("api", "api"))) == {"ok": True}
        assert (await asyncio.wait_for(task, 1)).status == "skipped"

    @pytest.mark.asyncio
    async def test_cannot_answer_a_generic_question(self, monkeypatch):
        mod = _main()

        async def owned(cid, current):
            return {}

        monkeypatch.setattr(research, "_owned_conversation", owned)
        run = run_registry.Run("c-human")
        run_registry._runs["c-human"] = run
        task, rid = await self._pending_kind(run, kind="question")

        # The legacy desktop route refuses a question; the generic route
        # answers it.
        assert (await mod.desktop_handoff_endpoint(
            "c-human", mod.HandoffAnswer(outcome="done"),
            ("api", "api"))) == {"ok": False}
        assert run.human.pending is not None
        body = mod.HumanAnswerRequest(outcome="answered", answer="A")
        assert (await mod.human_answer_endpoint(
            "c-human", rid, body, ("api", "api"))) == {"ok": True}
        assert (await asyncio.wait_for(task, 1)).answer == "A"
