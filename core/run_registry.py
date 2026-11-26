"""
Detached agent runs — a turn outlives the HTTP connection that started it.

Why this exists
---------------
The agent used to run *inside* the StreamingResponse generator. On a client
disconnect (refresh, closed tab, laptop sleep, network blip) Starlette cancels
that generator, so a multi-minute research turn died mid-run: sandbox killed,
no assistant row, no snapshot — and the frontend's recovery poll waited on a
DB row that would never be written.

Now each streaming turn runs as a background task that appends its SSE
events to an in-memory buffer; HTTP responses are only *subscribers* to that
buffer. A dropped subscriber costs nothing; the client re-attaches with
`GET /runs/{conversation_id}?after=N` and replays from event N. Stopping a run
is an explicit `POST /runs/{conversation_id}/cancel`.

Scope: one uvicorn worker (the documented deployment), so a process-local
registry is sufficient. A backend restart still loses in-flight runs.
"""

import asyncio
import json
import time
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

from agent.human_requests import HumanRequestBroker
from agent.steering import SteerQueue
from core import user_events
from core.async_utils import wait_event
from core.config import logger

# Finished runs stay attachable this long, so a client that dropped just
# before the end can still replay the tail (incl. `complete`).
FINISHED_TTL = 600
# Idle subscribers get an SSE comment this often — keeps intermediaries from
# timing out a connection while a long tool call produces no events.
KEEPALIVE_SECONDS = 15
KEEPALIVE = ": keepalive\n\n"
DONE_EVENT = "data: [DONE]\n\n"


class RunConflict(Exception):
    """A run is already active for this conversation."""


class Run:
    def __init__(self, conversation_id: str, human_available: bool = True,
                 owner: Optional[str] = None, ask_available: Optional[bool] = None):
        self.conversation_id = conversation_id
        # The conversation's user_id — who hears this run start and end on
        # their live event stream (user_events).
        self.owner = owner
        self._end_announced = False
        self.events: List[str] = []
        self.done = False
        # "Closed" = no longer blocks a new turn for this conversation: set
        # once [DONE] is out (the tail — log write, DB bookkeeping — still runs,
        # but the turn is over as far as the user is concerned) or once a
        # cancel was requested (unwinding + sandbox kill can take seconds, and
        # a cancelled run persists nothing — a Javis task's kept process is
        # settled before the next question is stored, turn_checkpoints.py — so
        # nothing can collide with the next turn). Without this, "stop → resend" and "answer arrives → send
        # the follow-up" both hit a spurious 409.
        self.closed = False
        self.finished_at: Optional[float] = None
        # Set with [DONE]: the answer is out and stored. The generator may still
        # be cleaning up (javis_tasks._watch).
        self.ended = asyncio.Event()
        self.task: Optional[asyncio.Task] = None
        # The turn's AgentLoop, attached by stream_qa once created (the run is
        # registered before the loop exists). Endpoints that need live
        # turn-scoped state (the desktop takeover) read it from here.
        self.agent_loop = None
        # Human-interaction broker (dra-ask / desktop ask-human). Lives on the
        # Run, not the loop, so the answer endpoint can find it immediately —
        # `start_run` registers the Run before `stream_qa` builds the loop.
        # Unattended runs (scheduled tasks) pass False: nobody is there to
        # answer, so a question must return `unavailable` at once instead of
        # parking the turn for the whole timeout.
        # `ask_available` splits questions from steering: a Javis event turn
        # has nobody to ask (it would park the main line for the whole
        # timeout) but the owner may still type into it (javis.md §P3.21).
        self.human = HumanRequestBroker(
            available=human_available if ask_available is None else ask_available)
        # Messages the user sends while the turn runs (POST .../steer). Same
        # availability as questions: an unattended run has nobody to steer it.
        self.steer = SteerQueue(available=human_available)
        self._changed = asyncio.Event()

    def _push(self, event: str) -> None:
        self.events.append(event)
        if event == DONE_EVENT:
            self.closed = True
            self.ended.set()
            self._announce_end()
        self._changed.set()

    def _finish(self) -> None:
        self.done = True
        self.finished_at = time.time()
        self._announce_end()
        self._changed.set()

    def _announce_end(self) -> None:
        """The run stopped counting as active (is_active → False) — once.
        Fired when [DONE] is pushed (the assistant row is already written by
        then), on cancel, and as a backstop when the task ends."""
        if self._end_announced:
            return
        self._end_announced = True
        user_events.publish(self.owner, "run", conversation_id=self.conversation_id, active=False)

    async def subscribe(self, after: int = 0) -> AsyncIterator[str]:
        """Yield buffered events from index `after`, then live ones until the
        run finishes. Cancelling the subscriber never touches the run.

        Opens with a `: now <epoch>` SSE comment (server clock): events carry
        a server `ts`, and the client needs the server's *current* time to
        map those onto its own clock (skew) when replaying. A comment, not an
        event, so it never shifts the `after` offsets."""
        yield f": now {time.time():.3f}\n\n"
        pos = max(0, after)
        while True:
            if pos < len(self.events):
                chunk = self.events[pos:]
                pos += len(chunk)
                for ev in chunk:
                    yield ev
                continue
            if self.done:
                return
            self._changed.clear()
            # wait_event: 3.10's wait_for can swallow a cancellation that
            # races the event (async_utils) — a dead subscriber that never
            # unwinds.
            if not await wait_event(self._changed, KEEPALIVE_SECONDS):
                yield KEEPALIVE


_runs: Dict[str, Run] = {}


def _sweep() -> None:
    now = time.time()
    for cid in [c for c, r in _runs.items()
                if r.done and r.finished_at and now - r.finished_at > FINISHED_TTL]:
        _runs.pop(cid, None)


def get_run(conversation_id: str) -> Optional[Run]:
    _sweep()
    return _runs.get(conversation_id)


def waiting_runs(owner: str) -> List[Tuple[str, Dict[str, Any]]]:
    """(conversation id, pending human request) of every live run of `owner`
    that waits on them right now (dra-ask / ask-human), oldest first."""
    _sweep()
    out = [(cid, r.human.pending) for cid, r in _runs.items()
           if r.owner == owner and not r.done and not r.closed]
    # A task's question to Javis is not the owner's (yet): human_requests.escalate.
    return sorted(((cid, p) for cid, p in out if p and p.get("to") != "javis"), key=lambda x: x[1]["started_at"])


def is_active(conversation_id: str) -> bool:
    """A turn is in flight and a new one must wait (409)."""
    r = get_run(conversation_id)
    return bool(r and not r.done and not r.closed)


def start_run(conversation_id: str, agen: AsyncIterator[str],
              human_available: bool = True, owner: Optional[str] = None,
              ask_available: Optional[bool] = None) -> Run:
    """Drive `agen` (the SSE event generator, persistence included) in a
    background task. Synchronous check-and-register: no await between them,
    so two concurrent requests can't both start a run for one conversation.

    A *closed* run (finished its turn, or cancelled) may still be unwinding;
    it is simply replaced — its task keeps its own Run object and finishes
    on its own."""
    if is_active(conversation_id):
        raise RunConflict(conversation_id)
    run = Run(conversation_id, human_available=human_available, owner=owner,
              ask_available=ask_available)

    async def _drive():
        try:
            async for ev in agen:
                run._push(ev)
        except asyncio.CancelledError:
            logger.info(f"Run cancelled: {conversation_id}")
            run._push('data: {"type": "error", "message": "\\n\\n⚠️ 已停止生成"}\n\n')
            run._push(DONE_EVENT)
            raise
        except Exception as e:
            logger.error(f"Run failed: {conversation_id}: {e}")
            run._push("data: " + json.dumps({"type": "error", "message": f"\n\n⚠️ Error: {e}"},
                                             ensure_ascii=False) + "\n\n")
            run._push(DONE_EVENT)
        finally:
            # A pending human request dies with the run: resolve its waiter
            # with `cancelled` so a tool task unwinding doesn't hang on it.
            run.human.shutdown()
            run._finish()

    _runs[conversation_id] = run
    run.task = asyncio.create_task(_drive())
    # After registering: a client re-reading the list on this event must
    # already see the conversation as running.
    user_events.publish(owner, "run", conversation_id=conversation_id, active=True)
    return run


def cancel_runs_of(owner: str) -> int:
    """Stop every live run an account owns (the account was disabled)."""
    return sum(cancel_run(cid) for cid, r in list(_runs.items()) if r.owner == owner)


def cancel_run(conversation_id: str) -> bool:
    r = get_run(conversation_id)
    if not r or r.done or r.closed or not r.task:
        return False
    r.closed = True  # the conversation is free for a new turn right away
    r._announce_end()
    # Unblock a pending dra-ask / ask-human BEFORE the task cancel: the tool
    # task can then unwind promptly instead of waiting for cleanup.
    r.human.cancel_pending("cancelled")
    r.steer.close()
    r.task.cancel()
    return True
