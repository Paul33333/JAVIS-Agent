"""async_utils: cancellation-safe waits around events and queues.

Python 3.10's asyncio.wait_for returns the inner result instead of raising
when a cancellation races the inner completion — the scheduler's stop() hung
on that in CI (tests/test_scheduler.py::test_loop_starts_wakes_and_stops,
3.10 only). These pin the semantics the helpers exist for.
"""

import asyncio

import pytest

from core.async_utils import TIMEOUT, wait_event, wait_get


class TestWaitEvent:
    @pytest.mark.asyncio
    async def test_set_event_returns_true(self):
        ev = asyncio.Event()
        ev.set()
        assert await wait_event(ev, 1) is True

    @pytest.mark.asyncio
    async def test_timeout_returns_false(self):
        ev = asyncio.Event()
        assert await wait_event(ev, 0.01) is False

    @pytest.mark.asyncio
    async def test_cancel_wins_when_the_event_fires_first(self):
        # The 3.10 race: the inner wait completes, then the cancellation
        # lands before the waiting task resumes. wait_for returned True and
        # the task lived on; a cancellation must win instead.
        ev = asyncio.Event()
        entered = asyncio.Event()
        result = []

        async def waiter():
            entered.set()
            result.append(await wait_event(ev, 10))

        t = asyncio.create_task(waiter())
        await entered.wait()
        await asyncio.sleep(0)          # suspended inside the wait
        ev.set()                        # completes the inner wait
        asyncio.get_running_loop().call_soon(t.cancel)
        with pytest.raises(asyncio.CancelledError):
            await t
        assert result == []             # never reported a result


class TestWaitGet:
    @pytest.mark.asyncio
    async def test_item_is_returned(self):
        q = asyncio.Queue()
        q.put_nowait("x")
        assert await wait_get(q, 1) == "x"

    @pytest.mark.asyncio
    async def test_timeout_returns_the_sentinel(self):
        q = asyncio.Queue()
        assert await wait_get(q, 0.01) is TIMEOUT

    @pytest.mark.asyncio
    async def test_cancel_wins_when_an_item_arrives_first(self):
        q = asyncio.Queue()
        entered = asyncio.Event()
        result = []

        async def waiter():
            entered.set()
            result.append(await wait_get(q, 10))

        t = asyncio.create_task(waiter())
        await entered.wait()
        await asyncio.sleep(0)
        q.put_nowait("x")               # completes the inner get
        asyncio.get_running_loop().call_soon(t.cancel)
        with pytest.raises(asyncio.CancelledError):
            await t
        assert result == []
