"""Cancellation-safe asyncio waits.

Python 3.10's `asyncio.wait_for` swallows a cancellation that lands in the
window where the inner awaitable has already completed:

    except exceptions.CancelledError:
        if fut.done():
            return fut.result()          # asyncio/tasks.py, 3.10

The task then keeps running as if it had never been cancelled. A scheduler
loop waiting on an Event hit exactly this in CI (3.10 only): `stop()`
cancelled `_main` just as a finishing run set the wake event, `wait_for`
returned normally, and `await stop()` hung until the job's timeout. 3.11+
rewrote `wait_for` and is immune, but 3.10 is the declared floor (setup.sh),
and the SSE keepalive loops use the same shape.

`asyncio.wait()` has no such branch — a cancellation always propagates —
so these helpers are built on it.
"""

import asyncio
from typing import Any

# Distinct from any value a Queue can carry: callers compare with `is`.
TIMEOUT = object()


async def _wait_one(awaitable, timeout: float) -> Any:
    task = asyncio.ensure_future(awaitable)
    try:
        done, _pending = await asyncio.wait({task}, timeout=timeout)
    finally:
        if not task.done():
            task.cancel()
    if task in done and not task.cancelled():
        return task.result()
    return TIMEOUT


async def wait_event(event: asyncio.Event, timeout: float) -> bool:
    """Wait for `event` up to `timeout`. True when set, False on timeout."""
    return await _wait_one(event.wait(), timeout) is not TIMEOUT


async def wait_get(queue: "asyncio.Queue[Any]", timeout: float) -> Any:
    """`await queue.get()` with a timeout; returns TIMEOUT when it fires."""
    return await _wait_one(queue.get(), timeout)
