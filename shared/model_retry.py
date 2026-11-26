"""
Whether a failed model call is worth repeating, and how long to wait first.

A long turn is dozens of rounds; one dropped connection used to end it, losing
the work with it (a failed turn is not snapshotted). The SDK's own retries do
not cover a stream that breaks after its first byte, and spend themselves in
seconds, so the loops retry for themselves with the SDK's turned off.

Exceptions are recognised by status code and class name, so this file stays
stdlib-only and does not care which of openai / httpx raised them: it ships
verbatim into the sandbox next to dra-subagent, like context_compaction.py.
"""

import asyncio
import re
import time
from typing import Callable, Optional, Tuple

DELAYS = (2, 5, 15, 30, 60)  # seconds; the last repeats until the budget is gone

# A provider's error event in the middle of a stream has no status code.
_STREAM_ERROR_RE = re.compile(
    r"overload|rate.?limit|too many requests|server.?error|internal error"
    r"|unavailable|timed? ?out|temporar|try again",
    re.IGNORECASE,
)


class StreamCutOff(Exception):
    """The stream ended without a finish_reason: the connection was closed
    cleanly, but the model had not finished. Both endpoints we measured send
    one on every completed stream (probed 2026-11-06)."""


def retry_reason(e: BaseException) -> Optional[str]:
    """Why `e` is worth retrying ("connection" | "timeout" | "rate_limit" |
    "server_error" | "stream_cut"), or None when repeating the request cannot
    help (a bad request, a bad key, no balance, a forbidden route)."""
    if isinstance(e, StreamCutOff):
        return "stream_cut"
    status = getattr(e, "status_code", None)
    if isinstance(status, int):
        if status == 429:
            return "rate_limit"
        if status == 408:
            return "timeout"
        if status == 409 or status >= 500:
            return "server_error"
        return None
    names = {c.__name__ for c in type(e).__mro__}
    if (names & {"APITimeoutError", "TimeoutException"}
            or isinstance(e, (TimeoutError, asyncio.TimeoutError))):
        return "timeout"
    if names & {"APIConnectionError", "TransportError"} or isinstance(e, ConnectionError):
        return "connection"
    if type(e).__name__ == "APIError" and _STREAM_ERROR_RE.search(str(e)):
        return "server_error"
    return None


def _retry_after(e: BaseException) -> Optional[float]:
    """The server's own wait, in seconds, when it named one."""
    headers = getattr(getattr(e, "response", None), "headers", None)
    if headers is None:
        return None
    for name, scale in (("retry-after-ms", 0.001), ("retry-after", 1.0)):
        try:
            seconds = float(headers.get(name)) * scale
        except (TypeError, ValueError):  # absent, or an HTTP date
            continue
        if seconds >= 0:
            return seconds
    return None


class RetryBudget:
    """One outage's retries: `max_wait` seconds from its first failure, failed
    attempts included. reset() once a model call has succeeded."""

    def __init__(self, max_wait: float, clock: Callable[[], float] = time.monotonic):
        self.max_wait = max_wait
        self.clock = clock
        self.attempt = 0
        self._first_failure: Optional[float] = None

    def next_delay(self, e: BaseException) -> Optional[float]:
        """Seconds to wait before the next attempt; None when out of budget."""
        now = self.clock()
        if self._first_failure is None:
            self._first_failure = now
        remaining = self.max_wait - (now - self._first_failure)
        if remaining <= 0:
            return None
        delay = float(DELAYS[min(self.attempt, len(DELAYS) - 1)])
        after = _retry_after(e)
        if after is not None:
            # Told to come back after the budget: report the failure now
            # instead of sitting through a wait that cannot end in a retry.
            if after > remaining:
                return None
            delay = max(delay, after)
        self.attempt += 1
        return min(delay, remaining)

    def reset(self):
        self.attempt = 0
        self._first_failure = None


def plan_retry(budget: RetryBudget, e: BaseException,
               deadline: Optional[float] = None) -> Optional[Tuple[str, float]]:
    """(reason, seconds to wait) when this failure goes again; None when it is
    final: permanent, out of budget, or the wait would run past `deadline`
    (epoch seconds, a sub-agent's time budget)."""
    reason = retry_reason(e)
    if reason is None:
        return None
    delay = budget.next_delay(e)
    if delay is None or (deadline is not None and time.time() + delay >= deadline):
        return None
    return reason, delay


def retry_call(call: Callable, max_wait: float, deadline: Optional[float] = None,
               on_retry: Optional[Callable] = None):
    """Blocking `call()` with retries, for the in-sandbox sub-agent's loop.
    `on_retry(reason, attempt, delay, error)` reports each one. The last
    failure raises."""
    budget = RetryBudget(max_wait)
    while True:
        try:
            return call()
        except Exception as e:
            plan = plan_retry(budget, e, deadline)
            if plan is None:
                raise
            reason, delay = plan
            if on_retry is not None:
                on_retry(reason, budget.attempt, delay, e)
            time.sleep(delay)
