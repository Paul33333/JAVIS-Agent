"""
Per-user live events — what changed, never what it changed to.

Why this exists
---------------
The sidebar used to learn about changes only by polling: the conversation
list every 8 s *while it knew of a running turn*, the scheduled-task inbox
every 20 s. Anything done elsewhere — another tab, another device, an API
caller, a run started from somewhere else — stayed invisible until a reload,
and clicking a conversation deleted in another tab was a 404.

`GET /events` is one long-lived SSE stream per browser (its tabs elect one
connection between them — see frontend/src/store/liveEvents.ts). Events are
INVALIDATIONS: a topic plus ids (`conversations`, `run`, `inbox`, `projects`),
and the client re-reads the endpoint it already uses. Every endpoint's
ownership and shape rules stay the single source of truth, and the stream
carries nothing worth stealing — no titles, no content.

Delivery is best-effort and process-local (one uvicorn worker, the same scope
as run_registry). Every subscription opens with `hello`, on which the client
re-reads everything, so a missed event — reconnect, restart, overflow — costs
latency, never correctness.
"""

import asyncio
import json
import time
from typing import AsyncIterator, Dict, Optional, Set

from core.async_utils import TIMEOUT, wait_get

KEEPALIVE_SECONDS = 15
KEEPALIVE = ": keepalive\n\n"
# A subscriber this far behind has stopped reading (or is about to): its
# backlog is dropped for a single `resync`, which means "re-read everything".
QUEUE_MAX = 256
# The API key sees the owner-less rows only (see _owns), so it hears theirs.
API_USER = "api"


def _line(event: dict) -> str:
    return "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"


_RESYNC = _line({"type": "resync"})
_CLOSE = object()  # ends a stream, see disconnect()


class _Subscriber:
    __slots__ = ("queue", "overflowed")

    def __init__(self):
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_MAX)
        self.overflowed = False

    def offer(self, line: str) -> None:
        if self.overflowed:
            return  # a resync is queued; it covers this event too
        try:
            self.queue.put_nowait(line)
        except asyncio.QueueFull:
            while not self.queue.empty():
                self.queue.get_nowait()
            self.queue.put_nowait(_RESYNC)
            self.overflowed = True

    def close(self) -> None:
        while not self.queue.empty():
            self.queue.get_nowait()
        self.queue.put_nowait(_CLOSE)
        self.overflowed = True  # nothing else gets queued behind it


_subs: Dict[str, Set[_Subscriber]] = {}


def subscriber_count(user_id: Optional[str] = None) -> int:
    if user_id is not None:
        return len(_subs.get(user_id, ()))
    return sum(len(s) for s in _subs.values())


def publish(owner: Optional[str], type_: str, **data) -> None:
    """Tell `owner`'s open streams that `type_` changed.

    Synchronous and never raises — it is called right after a DB write, and a
    notification must not be able to fail the write's request. `owner` None
    (an API-created conversation) reaches only the API key."""
    try:
        line = _line({"type": type_, **data, "ts": round(time.time(), 3)})
    except (TypeError, ValueError):
        return
    for sub in tuple(_subs.get(owner or API_USER, ())):
        sub.offer(line)


def disconnect(user_id: str) -> None:
    """End a disabled account's open streams. The client reconnects, gets a 401
    and signs out, so an idle tab leaves right away."""
    for sub in _subs.get(user_id, ()):
        sub.close()


async def subscribe(user_id: str) -> AsyncIterator[str]:
    """The `/events` stream for one connection: `: now`, `hello`, then live
    events, with a keepalive comment whenever nothing happened for
    KEEPALIVE_SECONDS. Unregisters itself when the client goes away."""
    sub = _Subscriber()
    _subs.setdefault(user_id, set()).add(sub)
    try:
        yield f": now {time.time():.3f}\n\n"
        yield _line({"type": "hello"})
        while True:
            # wait_get: 3.10's wait_for can swallow a cancellation that races
            # the queue item (async_utils).
            line = await wait_get(sub.queue, KEEPALIVE_SECONDS)
            if line is TIMEOUT:
                yield KEEPALIVE
                continue
            if line is _CLOSE:
                return
            if line is _RESYNC:
                sub.overflowed = False
            yield line
    finally:
        subs = _subs.get(user_id)
        if subs is not None:
            subs.discard(sub)
            if not subs:
                _subs.pop(user_id, None)
