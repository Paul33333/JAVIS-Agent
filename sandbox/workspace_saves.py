"""Workspace saves still running after a turn has answered.

A streaming turn delivers `complete` + `[DONE]` first and only then snapshots
its workspace (zip + sandbox→OSS upload, which took 600 s and failed on
2026-11-07's evening link while the result cards waited for it). From
`[DONE]` on the conversation is free for a new turn, so everything that reads
the conversation's snapshot state must first wait for that save:

- the next turn, before it picks the snapshot to restore and writes the
  system prompt's workspace section (routers.research._stream_with_persistence,
  the non-streaming branch, scheduled runs);
- /workspace-file and /workspace-archive, which serve the latest snapshot.

In-process state: the backend is a single uvicorn worker, and a restart kills
the save anyway (the turn persisted a fallback state before answering — see
AgentLoop._mark_workspace_unsaved).
"""

import asyncio
from typing import Dict

from core.async_utils import wait_event

_pending: Dict[str, asyncio.Event] = {}


def begin(conversation_id: str) -> asyncio.Event:
    """Mark a save as running; returns the token `end` needs."""
    ev = asyncio.Event()
    _pending[conversation_id] = ev
    return ev


def end(conversation_id: str, token: asyncio.Event) -> None:
    """The save finished (or died). Only the save that began it clears the
    entry — a newer one may have replaced it after a timed-out wait."""
    if _pending.get(conversation_id) is token:
        _pending.pop(conversation_id, None)
    token.set()


def is_pending(conversation_id: str) -> bool:
    return conversation_id in _pending


async def wait(conversation_id: str, timeout: float) -> bool:
    """Wait for the conversation's running save. True when none is running
    (any more), False when `timeout` passed first."""
    ev = _pending.get(conversation_id)
    if ev is None:
        return True
    return await wait_event(ev, timeout)
