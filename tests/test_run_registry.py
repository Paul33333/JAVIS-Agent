"""Tests for run_registry — detached runs that outlive their HTTP subscriber."""

import asyncio

import pytest

from core import run_registry


@pytest.fixture(autouse=True)
def _clean_registry():
    run_registry._runs.clear()
    yield
    for r in list(run_registry._runs.values()):
        if r.task and not r.task.done():
            r.task.cancel()
    run_registry._runs.clear()


def _events(n, delay=0.01, log=None):
    async def gen():
        try:
            for i in range(n):
                await asyncio.sleep(delay)
                yield f"data: {i}\n\n"
            if log is not None:
                log.append("persisted")  # stands in for the DB write after `complete`
        finally:
            if log is not None:
                log.append("closed")
    return gen()


async def _collect(agen, limit=None, comments=False):
    """Collect subscriber output; SSE comments (`: now`, keepalive) are
    dropped unless asked for, so assertions see only the event stream."""
    out = []
    async for ev in agen:
        if ev.startswith(":") and not comments:
            continue
        out.append(ev)
        if limit and len(out) >= limit:
            break
    return out


class TestDetachedRun:
    @pytest.mark.asyncio
    async def test_subscriber_disconnect_does_not_stop_run(self):
        # The incident: a dropped client used to cancel the whole turn.
        log = []
        run = run_registry.start_run("c1", _events(5, log=log))
        sub = run.subscribe(0)
        first = await _collect(sub, limit=2)
        await sub.aclose()  # client goes away
        await run.task
        assert first == ["data: 0\n\n", "data: 1\n\n"]
        assert run.done
        assert len(run.events) == 5
        assert log == ["persisted", "closed"]

    @pytest.mark.asyncio
    async def test_reattach_replays_from_offset(self):
        run = run_registry.start_run("c1", _events(5))
        await run.task
        tail = await _collect(run_registry.get_run("c1").subscribe(3))
        assert tail == ["data: 3\n\n", "data: 4\n\n"]

    @pytest.mark.asyncio
    async def test_live_subscriber_gets_everything_in_order(self):
        run = run_registry.start_run("c1", _events(4))
        got = await _collect(run.subscribe(0))
        assert got == [f"data: {i}\n\n" for i in range(4)]

    @pytest.mark.asyncio
    async def test_second_run_same_conversation_conflicts(self):
        run_registry.start_run("c1", _events(50))
        assert run_registry.is_active("c1")
        with pytest.raises(run_registry.RunConflict):
            run_registry.start_run("c1", _events(1))
        # other conversations are independent
        run_registry.start_run("c2", _events(1))

    @pytest.mark.asyncio
    async def test_new_run_allowed_after_previous_finished(self):
        run = run_registry.start_run("c1", _events(1))
        await run.task
        assert not run_registry.is_active("c1")
        run_registry.start_run("c1", _events(1))

    @pytest.mark.asyncio
    async def test_cancel_stops_generator_and_notifies(self):
        log = []
        run = run_registry.start_run("c1", _events(1000, log=log))
        await asyncio.sleep(0.05)
        assert run_registry.cancel_run("c1") is True
        with pytest.raises(asyncio.CancelledError):
            await run.task
        assert run.done
        assert log == ["closed"]  # generator unwound (sandbox cleanup path), never persisted
        assert '"type": "error"' in run.events[-2]
        assert run.events[-1] == "data: [DONE]\n\n"
        assert run_registry.cancel_run("c1") is False  # already finished

    @pytest.mark.asyncio
    async def test_generator_exception_becomes_error_event(self):
        async def boom():
            yield "data: 0\n\n"
            raise RuntimeError("kaput")
        run = run_registry.start_run("c1", boom())
        await run.task
        assert "kaput" in run.events[1]
        assert run.events[-1] == "data: [DONE]\n\n"
        assert run.done

    @pytest.mark.asyncio
    async def test_idle_subscriber_gets_keepalive(self, monkeypatch):
        monkeypatch.setattr(run_registry, "KEEPALIVE_SECONDS", 0.02)
        run = run_registry.start_run("c1", _events(1, delay=0.1))
        got = await _collect(run.subscribe(0), comments=True)
        assert run_registry.KEEPALIVE in got
        assert got[-1] == "data: 0\n\n"

    @pytest.mark.asyncio
    async def test_finished_run_expires_after_ttl(self, monkeypatch):
        run = run_registry.start_run("c1", _events(1))
        await run.task
        assert run_registry.get_run("c1") is run
        run.finished_at -= run_registry.FINISHED_TTL + 1
        assert run_registry.get_run("c1") is None

    @pytest.mark.asyncio
    async def test_subscribe_opens_with_server_clock_comment(self):
        # The client maps event `ts` (server clock) onto its own clock with it;
        # a comment, so it never counts toward the `after` offset.
        run = run_registry.start_run("c1", _events(2))
        got = await _collect(run.subscribe(1), comments=True)
        assert got[0].startswith(": now ")
        float(got[0][len(": now "):].strip())
        assert got[1:] == ["data: 1\n\n"]


class TestClosedRunsDoNotBlock:
    """A turn that is over for the user must not 409 the next one, even while
    its tail (log write / DB bookkeeping / sandbox kill) is still running."""

    @pytest.mark.asyncio
    async def test_done_event_frees_the_conversation(self):
        gate = asyncio.Event()

        async def gen():
            yield "data: {\"type\": \"complete\"}\n\n"
            yield run_registry.DONE_EVENT
            await gate.wait()  # the slow tail after [DONE]

        run = run_registry.start_run("c1", gen())
        await asyncio.sleep(0.02)
        assert not run.done           # tail still running…
        assert not run_registry.is_active("c1")  # …but the user may go on
        new = run_registry.start_run("c1", _events(1))
        assert run_registry.get_run("c1") is new
        gate.set()
        await run.task                # the old run still finishes on its own
        assert run.done

    @pytest.mark.asyncio
    async def test_cancel_frees_the_conversation_immediately(self):
        run = run_registry.start_run("c1", _events(1000))
        await asyncio.sleep(0.02)
        assert run_registry.cancel_run("c1") is True
        # No await in between: stop → resend must not see a 409.
        assert not run_registry.is_active("c1")
        new = run_registry.start_run("c1", _events(1))
        assert run_registry.get_run("c1") is new
        with pytest.raises(asyncio.CancelledError):
            await run.task
        await new.task
        assert new.events == ["data: 0\n\n"]

    @pytest.mark.asyncio
    async def test_open_run_still_conflicts(self):
        run_registry.start_run("c1", _events(50))
        await asyncio.sleep(0.02)
        with pytest.raises(run_registry.RunConflict):
            run_registry.start_run("c1", _events(1))


class TestHumanBrokerLifecycle:
    """The ask-human broker lives on the Run, so the answer endpoint can find
    it before the AgentLoop exists, and it dies with the run."""

    @pytest.mark.asyncio
    async def test_run_has_available_broker_then_shuts_down(self):
        run = run_registry.start_run("c1", _events(1))
        assert run.human.available is True
        await run.task
        assert run.human.available is False

    @pytest.mark.asyncio
    async def test_cancel_resolves_pending_request(self):
        run = run_registry.start_run("c1", _events(1000))
        req = asyncio.ensure_future(run.human.request("question", "Q?", timeout=30))
        while run.human.pending is None:
            await asyncio.sleep(0)
        assert run_registry.cancel_run("c1") is True
        r = await asyncio.wait_for(req, 1)
        assert r.status == "cancelled"
        with pytest.raises(asyncio.CancelledError):
            await run.task

    @pytest.mark.asyncio
    async def test_normal_completion_resolves_pending_request(self):
        run = run_registry.start_run("c1", _events(1))
        req = asyncio.ensure_future(run.human.request("question", "Q?", timeout=30))
        while run.human.pending is None:
            await asyncio.sleep(0)
        await run.task
        r = await asyncio.wait_for(req, 1)
        assert r.status == "cancelled"
        assert run.human.available is False

    @pytest.mark.asyncio
    async def test_replacement_run_has_a_distinct_broker(self):
        run1 = run_registry.start_run("c1", _events(1))
        await run1.task
        run2 = run_registry.start_run("c1", _events(1))
        assert run1.human is not run2.human
        await run2.task
