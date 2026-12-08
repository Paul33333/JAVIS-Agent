"""
A turn's process, saved while it runs (docs/architecture/javis.md §P3.37).

A turn's assistant row is written when it answers. A turn that was stopped, or
died with the backend, used to leave nothing but its question: of six ended
Javis tasks looked at on 2026-11-23, one an hour long, none kept a step.

A `TurnCheckpoint` shares the loop's `segments` list and writes it to
`turn_checkpoints` (never `messages`: a live turn's client builds its own copy
from the event stream) at round boundaries and before each command,
at most every `config.turn_checkpoint_seconds` (a later step waits for the
window's end). Then exactly one of:
- the turn answered or failed on its own: its row has everything, `discard`;
- it was stopped (`run_registry.cancel_run`): `settle(STOPPED)` turns it into
  an assistant row flagged with `error`;
- the backend died: `recover` does the same at the next boot (`INTERRUPTED`).

A stopped run frees its conversation at once and unwinds for seconds (its
sandbox), so a new turn settles what is left *before* its question is stored
(`settle_conversation`): the row lands under its own question. A settled
checkpoint is closed, and the unwinding run's own settle does nothing.

On for the conversations of Javis tasks only.
"""

import asyncio
import json
import time
import uuid
from typing import Any, Awaitable, Callable, Dict, List, Optional

from core import db, segments as segments_mod
from core.config import config, logger

STOPPED = "已停止生成"
INTERRUPTED = "后端重启，这一轮中断了"

_live: Dict[str, List["TurnCheckpoint"]] = {}


def is_cut_short(error: Optional[str]) -> bool:
    """An errored row that is a stopped / interrupted turn's saved process."""
    return error in (STOPPED, INTERRUPTED)


class TurnCheckpoint:
    def __init__(self, conversation_id: str):
        self.id = uuid.uuid4().hex
        self.conversation_id = conversation_id
        self.segments: List[dict] = []
        self.token_usage: Optional[dict] = None
        self._finish: Optional[Callable[[], Awaitable[None]]] = None
        self._started = time.time()
        self._last = 0.0
        self._size = 0
        self._timer: Optional[asyncio.TimerHandle] = None
        self._saving: Optional[asyncio.Task] = None     # kept, or it could be collected mid-save
        self._closed = False
        self._lock = asyncio.Lock()
        _live.setdefault(conversation_id, []).append(self)

    def attach(self, segments: List[dict], token_usage: Optional[dict] = None,
               finish: Optional[Callable[[], Awaitable[None]]] = None) -> None:
        """Called by the loop with its own lists: later steps are seen here.
        `finish`: what a turn that ends stores besides (its sub-agents'
        trajectories), before its process becomes a message."""
        self.segments, self.token_usage, self._finish = segments, token_usage, finish

    def _fields(self) -> Dict[str, Any]:
        usage = self.token_usage if (self.token_usage or {}).get("total_tokens") else None
        return {"segments": segments_mod.dumps(self.segments), "token_usage": json.dumps(usage) if usage else None,
                "processing_time": time.time() - self._started}

    async def tick(self, force: bool = False) -> None:
        """At a round boundary. Never raises into the turn."""
        if self._closed or not self.segments:
            return
        now = time.time()
        if not force:
            if len(self.segments) == self._size:
                return
            wait = self._last + config.turn_checkpoint_seconds - now
            if wait > 0:
                # Not dropped: the step may be a command that runs for an hour,
                # and which one it was is what a later round needs most.
                if self._timer is None:
                    self._timer = asyncio.get_running_loop().call_later(wait, self._late)
                return
        try:
            async with self._lock:
                if self._closed:
                    return
                self._last, self._size = now, len(self.segments)
                await db.save_turn_checkpoint(self.id, self.conversation_id, **self._fields())
        except Exception as e:
            logger.warning(f"Checkpoint of {self.conversation_id} not saved: {e}")

    def _late(self) -> None:
        self._timer = None
        self._saving = asyncio.get_running_loop().create_task(self.tick())

    def _close(self) -> None:
        self._closed = True
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        cps = _live.get(self.conversation_id, [])
        if self in cps:
            cps.remove(self)
        if not cps:
            _live.pop(self.conversation_id, None)

    async def settle(self, error: str) -> bool:
        """The turn ended without an answer: its process becomes a message."""
        try:
            async with self._lock:
                if self._closed:
                    return False
                self._close()
                if not self.segments:
                    await db.delete_turn_checkpoint(self.id)
                    return False
                if self._finish is not None:
                    try:
                        await self._finish()
                    except Exception as e:
                        logger.warning(f"Checkpoint of {self.conversation_id}: trajectories not stored: {e}")
                await db.settle_turn_checkpoint(self.id, self.conversation_id, error, **self._fields())
                return True
        except Exception as e:
            logger.warning(f"Checkpoint of {self.conversation_id} not kept: {e}")
            return False

    async def discard(self) -> None:
        """The turn's own row has it all."""
        try:
            async with self._lock:
                if self._closed:
                    return
                self._close()
                await db.delete_turn_checkpoint(self.id)
        except Exception as e:
            logger.warning(f"Checkpoint of {self.conversation_id} not removed: {e}")


def live_segments(conversation_id: Optional[str]) -> List[dict]:
    """The steps so far of the turn running in this conversation (the list
    the loop appends to: a copy)."""
    cps = _live.get(conversation_id or "", [])
    return list(cps[-1].segments) if cps else []


async def settle_conversation(conversation_id: Optional[str]) -> None:
    """Before a new turn's question is stored: whatever a stopped turn of this
    conversation has not written yet. Only for a conversation with no active run."""
    for cp in list(_live.get(conversation_id or "", [])):
        await cp.settle(STOPPED)


async def recover() -> int:
    """At boot, before anything starts a run: what the old process left."""
    _live.clear()
    n = 0
    for row in await db.list_turn_checkpoints():
        try:
            if await db.recover_turn_checkpoint(row["id"], INTERRUPTED):
                n += 1
        except Exception as e:
            logger.warning(f"Checkpoint {row['id']} not recovered: {e}")
    return n


def progress(segments: List[dict], max_chars: int) -> str:
    """Where a turn that did not answer had got to, in a few lines: how many
    steps, what it last said, its last commands."""
    calls = [s for s in segments if s.get("type") == "tool_call"]
    said = [str(s.get("content") or "").strip() for s in segments if s.get("type") == "answer"]
    said = [s for s in said if s]
    out = [f"已执行 {len(calls)} 步。"]
    if said:
        out.append("最后说的：" + said[-1][:max_chars // 2])
    if calls:
        out.append("最后几步：")
        for s in calls[-3:]:
            label = str(s.get("description") or "").strip()
            cmd = " ".join(str(s.get("command") or s.get("content") or "").split())[:160]
            out.append(f"- {label}：{cmd}" if label else f"- {cmd}")
    return "\n".join(out)[:max_chars]
