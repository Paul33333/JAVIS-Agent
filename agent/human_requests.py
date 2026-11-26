"""Run-level human-interaction broker.

One pending human request per turn.  A request parks the calling tool task on
a future until the user answers over HTTP (``POST /conversations/{id}/human/
{request_id}``) or the timeout fires.  The desktop hand-off (kind="desktop")
and the generic ``dra-ask`` command (kind="question") share this broker, so
the agent can wait for a human without depending on a desktop sandbox.

Why the broker lives on the Run: ``run_registry.start_run`` registers the Run
before ``stream_qa`` builds the AgentLoop, so the answer endpoint can always
find the live broker (no ``agent_loop is None`` race).  Request ids are UUIDs,
not per-run counters: a Run may be replaced while an old one unwinds, and an
integer id would let a stale tab answer the new run's first request.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, Optional

from core.config import config, logger, redact_secrets


@dataclass
class HumanAnswer:
    """The outcome of one wait-for-human call."""

    status: str          # answered | skipped | timeout | cancelled | unavailable | limit | busy
    answer: str = ""
    waited: float = 0.0
    by: str = "owner"    # owner | javis_typed | javis_event (a task's question to Javis)


class HumanRequestBroker:
    """One pending request at a time, with per-kind per-turn caps."""

    def __init__(self, available: bool = False):
        # `available` is deliberately false by default: the non-streaming and
        # connection-bound paths have no answer endpoint, and parking there
        # would hang the turn until the timeout.  Run-backed streaming turns
        # create the broker with available=True.
        self.available = available
        # A private wakeup event.  Do NOT reuse Run._changed: every subscriber
        # clears it, so it is not a single-consumer wakeup.  The AgentLoop
        # waits on this event alongside dctx.changed.
        self.changed = asyncio.Event()
        self._pending: Optional[Dict[str, Any]] = None
        self._counts: Dict[str, int] = {}
        # Optional observer, called with the public pending view when a
        # request starts waiting and with None when it settles (Javis tasks:
        # tell the owner a background task is waiting for them). Must not
        # block or raise into the turn.
        self.on_change: Optional[Callable[[Optional[Dict[str, Any]]], None]] = None
        # A Javis task's own round may ask Javis first (`dra-ask --javis`,
        # javis.md §P3.39); set by javis_tasks._launch.
        self.ask_javis = False

    # ── public state ─────────────────────────────────────────────────────

    @property
    def pending(self) -> Optional[Dict[str, Any]]:
        """Public view of the pending request (never exposes the future)."""
        h = self._pending
        if not h:
            return None
        return {
            "request_id": h["request_id"],
            "kind": h["kind"],
            "prompt": h["prompt"],
            "options": h["options"],
            "timeout": h["timeout"],
            "default": h["default"],
            "started_at": h["started_at"],
            "to": h.get("to", "owner"),
        }

    # ── caps / normalization ─────────────────────────────────────────────

    def _cap(self, kind: str) -> int:
        if kind == "javis":
            return max(1, int(config.javis_task_questions_max))
        if kind == "desktop":
            return max(1, int(config.computer_use_handoff_max_per_turn))
        return max(1, int(config.human_ask_max_per_turn))

    def _default_timeout(self, kind: str) -> float:
        if kind == "desktop":
            return float(config.computer_use_handoff_timeout)
        return float(config.human_ask_timeout)

    @staticmethod
    def _redact_cap(value: str, limit: int) -> str:
        return redact_secrets(str(value or ""))[:max(1, int(limit))]

    def _normalize(self, kind: str, prompt: str, options: Iterable[str],
                   default: str) -> tuple[str, tuple[str, ...], str]:
        if kind != "question":
            # Desktop instructions are shown to the user and returned to the
            # model; redact/cap them too, but they carry no options/default.
            return (redact_secrets(str(prompt or ""))[:config.human_ask_prompt_max_chars],
                    (), "")

        prompt = self._redact_cap(prompt, config.human_ask_prompt_max_chars)
        default = self._redact_cap(default, config.human_ask_default_max_chars)
        seen = set()
        opts = []
        for raw in options or ():
            opt = self._redact_cap(raw, config.human_ask_option_max_chars).strip()
            if not opt or opt in seen:
                continue
            seen.add(opt)
            opts.append(opt)
            if len(opts) >= max(1, int(config.human_ask_max_options)):
                break
        return prompt, tuple(opts), default

    # ── waiting primitive ────────────────────────────────────────────────

    async def request(self, kind: str, prompt: str,
                      options: Iterable[str] = (),
                      timeout: Optional[float] = None,
                      default: str = "",
                      extend_if: Optional[Callable[[], bool]] = None,
                      to: str = "owner", javis_wait: float = 0.0) -> HumanAnswer:
        """Park until the user answers/skips, or the timeout fires.

        ``to="javis"``: Javis has ``javis_wait`` seconds (or until it passes
        the question on, ``escalate``); then it is the owner's, for `timeout`.

        ``extend_if`` is called when the deadline passes; returning True
        extends the wait by 30 s.  The desktop hand-off uses it to avoid
        yanking the task away while a human is actively operating the screen.
        """
        if not self.available:
            return HumanAnswer("unavailable")
        if self._pending is not None:
            return HumanAnswer("busy")
        counted = "javis" if to == "javis" else kind
        if self._counts.get(counted, 0) >= self._cap(counted):
            return HumanAnswer("limit")

        prompt, opts, default = self._normalize(kind, prompt, options, default)
        if not prompt.strip():
            return HumanAnswer("unavailable")

        if timeout is None:
            timeout = self._default_timeout(kind)
        timeout = max(0.05, min(float(timeout), float(config.human_ask_timeout_max)))

        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        request_id = uuid.uuid4().hex
        t0 = time.monotonic()
        self._counts[counted] = self._counts.get(counted, 0) + 1
        first = max(0.05, float(javis_wait)) if to == "javis" else timeout
        self._pending = pending = {
            "request_id": request_id,
            "kind": kind,
            "prompt": prompt,
            "options": opts,
            "timeout": int(first),
            "default": default,
            "started_at": time.time(),
            "future": fut,
            "to": to,
            "owner_timeout": timeout,
            "deadline": t0 + first,
        }
        self.changed.set()
        logger.info(f"🙋 Human request ({kind}, {request_id}): {prompt[:200]}")
        self._notify_change(self.pending)

        status, answer, by = "timeout", "", "owner"
        try:
            while True:
                remaining = pending["deadline"] - time.monotonic()
                try:
                    status, answer, by = await asyncio.wait_for(
                        asyncio.shield(fut), max(0.0, remaining))
                    break
                except asyncio.TimeoutError:
                    # An answer can race the timeout: if the future resolved
                    # just as wait_for fired, use its result.
                    if fut.done():
                        status, answer, by = fut.result()
                        break
                    if time.monotonic() < pending["deadline"]:
                        continue                # escalated meanwhile: the owner's time runs
                    if pending["to"] == "javis" and self.escalate(request_id):
                        continue
                    if extend_if is not None and extend_if():
                        pending["deadline"] = time.monotonic() + 30.0
                        continue
                    status, answer = "timeout", ""
                    break
        finally:
            # Only clear our own request — an answer may already have cleared
            # it and a new request may have taken the slot.
            if self._pending and self._pending.get("request_id") == request_id:
                self._pending = None
            if not fut.done():
                fut.cancel()
            self.changed.set()
            self._notify_change(None)

        waited = time.monotonic() - t0
        logger.info(f"🙋 Human request {request_id} -> {status} after {waited:.0f}s")
        return HumanAnswer(status, answer or "", waited, by)

    def escalate(self, request_id: str) -> bool:
        """A question Javis did not answer is the owner's from now on."""
        h = self._pending
        if not h or h.get("request_id") != request_id or h["to"] != "javis" or h["future"].done():
            return False
        h["to"] = "owner"
        h["timeout"] = int(h["owner_timeout"])
        h["deadline"] = time.monotonic() + h["owner_timeout"]
        h["started_at"] = time.time()
        logger.info(f"🙋 Human request {request_id}: Javis → owner")
        self.changed.set()
        self._notify_change(self.pending)
        return True

    def _notify_change(self, view: Optional[Dict[str, Any]]) -> None:
        cb = self.on_change
        if cb is None:
            return
        try:
            cb(view)
        except Exception as e:      # an observer must never break the turn
            logger.warning(f"Human request observer failed: {e}")

    # ── answers / teardown ───────────────────────────────────────────────

    def answer(self, request_id: str, status: str, answer: str = "", by: str = "owner") -> bool:
        """Resolve a pending request.  Stale/mismatched/double answers -> False."""
        if status not in ("answered", "skipped"):
            return False
        h = self._pending
        if not h or h.get("request_id") != request_id or h["future"].done():
            return False
        self._pending = None
        h["future"].set_result((status, str(answer or ""), by))
        self.changed.set()
        return True

    def cancel_pending(self, status: str = "cancelled") -> None:
        """Resolve the pending request (run teardown / cancel).

        Sets the future's result rather than cancelling it: a late observer
        (the tool task unwinding) then sees a normal ``cancelled`` outcome.
        """
        h = self._pending
        if not h:
            return
        self._pending = None
        if not h["future"].done():
            h["future"].set_result((status, "", "owner"))
        self.changed.set()

    def shutdown(self) -> None:
        """The run is over: no future request can be answered."""
        self.available = False
        self.cancel_pending("cancelled")


def ask_result_text(status: str, answer: str = "", waited: float = 0.0,
                    default: str = "", by: str = "owner") -> str:
    """What the main agent is told after a ``dra-ask``.

    Every non-answered outcome tells the model not to repeat the same
    question and to continue with a stated assumption — otherwise a model
    that hit a genuine ambiguity re-asks in a loop.
    """
    secs = int(waited)
    default = redact_secrets(default or "")
    answer = redact_secrets(answer or "")
    if status == "answered" and by.startswith("javis"):
        if by == "javis_typed":
            return f"[Javis 已回答 · 主人发起] {answer}\n请按这个回答继续；不要重复提问。"
        return (f"[Javis 已回答 · 主人没有参与] {answer}\n"
                "这是材料和澄清，不是主人的批准：对外发送、发布、付款、删除、登录，或者要主人取舍的，仍然用 `dra-ask` 问主人。"
                "请据此继续；不要重复提问。")
    if status == "answered":
        if answer.strip():
            return (f"[用户已回答] 用户回答：{answer}\n"
                    "请按这个回答继续；不要重复提问。")
        return ("[用户已回答，但内容为空] 不要重复提问；"
                "请基于最合理的假设继续，并在最终回答中说明该假设。")
    if status == "timeout" and default:
        return (f"[等待超时] 等待 {secs} 秒无人回答，将按默认值继续：{default}\n"
                "请在最终回答中说明这一假设；不要重复提问。")
    if status == "skipped":
        return ("[用户跳过] 用户选择不回答这个问题。不要重复提问；"
                "请基于最合理的假设继续，并在最终回答中说明该假设。")
    if status == "timeout":
        return (f"[等待超时] 等待 {secs} 秒无人回答。不要重复提问；"
                "请基于最合理的假设继续，并在最终回答中说明该假设。")
    if status == "unavailable":
        return ("[无法询问用户] 当前没有可交互的用户界面。不要重复提问；"
                "请基于最合理的假设继续，并在最终回答中说明该假设。")
    if status == "limit":
        return ("[提问次数已用完] 本轮已多次询问用户。不要再次提问；"
                "请基于最合理的假设继续，并在最终回答中说明该假设。")
    if status == "busy":
        return ("[已有另一个问题在等待回答] 不要并发提问；"
                "请等待当前请求结束，或基于最合理的假设继续。")
    if status == "cancelled":
        return "[提问已取消] 本轮已停止。"
    return f"[提问结束] {status}"
