"""
Mid-run steering: messages the user sends WHILE a turn is running.

The browser posts them (`POST /conversations/{id}/steer`) into the run's
SteerQueue; the agent loop drains the queue at every round boundary (before
the next model call) and appends each one as a user message. A turn that is
about to end with steering still queued does not end: it runs another round
with the new message.

Lives on the Run (like the HumanRequestBroker), not on the AgentLoop, so the
endpoint can reach it the moment the run is registered.

`close()` is the race guard: the loop closes the queue in the same
synchronous step in which it decides to finish, and anything that slipped in
is handed back to the loop (which then does NOT finish). After close, `post`
refuses — the endpoint answers `ok: false` and the browser puts the text back
into the composer instead of losing it.
"""

import asyncio
import time
import uuid
from typing import Dict, List, Optional


class SteerQueue:
    def __init__(self, available: bool = True, max_chars: int = 4000,
                 max_per_turn: int = 20):
        # Unattended runs (scheduled tasks) have nobody to steer them.
        self.available = available
        self.max_chars = max_chars
        self.max_per_turn = max_per_turn
        self.closed = False
        self._items: List[Dict[str, object]] = []
        self._posted = 0
        self.changed = asyncio.Event()

    def post(self, text: str, sender: Optional[str] = None) -> Optional[str]:
        """Queue one message; its id, or None when the run cannot take it
        (unavailable, closed, empty, or over the per-turn cap). `sender`:
        None = the user typed it; `typed` / `event` = Javis sent it to its
        task, from a turn of that origin (`dra-task send`)."""
        text = (text or "").strip()[:self.max_chars]
        if not self.available or self.closed or not text:
            return None
        if self._posted >= self.max_per_turn:
            return None
        sid = uuid.uuid4().hex[:12]
        self._items.append({"id": sid, "text": text, "ts": time.time(), "sender": sender})
        self._posted += 1
        self.changed.set()
        return sid

    def pending(self) -> bool:
        return bool(self._items)

    def drain(self) -> List[Dict[str, object]]:
        items, self._items = self._items, []
        return items

    def close(self) -> List[Dict[str, object]]:
        """Stop accepting messages; return whatever is still queued."""
        self.closed = True
        self.changed.set()
        return self.drain()

    def reopen(self) -> None:
        """The loop closed the queue to finish, found late messages and
        carries on — let the user keep steering."""
        self.closed = False


JAVIS_SENDER = {"typed": "[来自 Javis · 主人发起]", "event": "[来自 Javis · 事件触发]",
                # Written by the host (`dra-task retry`), no word of it the model's.
                "retry": "[来自 Javis · 继续原任务]"}


def steer_message_text(text: str, sender: Optional[str] = None) -> str:
    """How a steering message reads in the model's context. A task's message
    from Javis must not pass for the owner's own words (javis.md §P3.36)."""
    if sender in JAVIS_SENDER:
        return (f"{JAVIS_SENDER[sender]} — Javis sent this while you were working; "
                "take it into account from now on, it may change the plan\n"
                f"{text}")
    return ("[用户在运行中补充 — the user sent this while you were working; "
            "take it into account from now on, it may change the plan]\n"
            f"{text}")
