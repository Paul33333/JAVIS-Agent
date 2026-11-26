"""
Throttle for password guessing (POST /auth/login, and the current-password
check of POST /auth/password).

Sliding windows of FAILED attempts, in memory: one uvicorn worker (the same
scope as run_registry), and a restart forgiving them costs nothing much. Three
windows per login attempt:

  * username + address — the ordinary case, someone guessing one password;
  * address            — one machine trying many usernames;
  * username           — many machines guessing one account. Loose on purpose:
                         a tight one would let anybody lock the owner out.

An attempt is counted BEFORE the password is checked and taken back when it was
right: bcrypt runs in a thread, and counting afterwards would let a burst of
parallel guesses all through. A throttled attempt is refused without bcrypt and
is not counted, so hammering does not extend the wait.

The address is the TCP peer, as uvicorn reports it (it reads X-Forwarded-For
from a loopback proxy only, i.e. our nginx). Behind the Vite dev server every
client is 127.0.0.1.
"""

import ipaddress
import time
from collections import deque
from typing import Deque, Dict, List, Optional, Tuple

WINDOW_SECONDS = 15 * 60
MAX_PER_USER_AND_ADDRESS = 10
MAX_PER_ADDRESS = 50
MAX_PER_USER = 100
MAX_KEYS = 20_000  # usernames are the client's text: bound what it can allocate

Key = Tuple[str, ...]
_failures: Dict[Key, Deque[float]] = {}


def _now() -> float:
    return time.monotonic()


def client_address(host: Optional[str]) -> str:
    """IPv6 by /64 (one client owns the whole prefix), anything else as it is."""
    try:
        ip = ipaddress.ip_address((host or "").split("%", 1)[0])
    except ValueError:
        return host or "?"
    if ip.version == 6:
        if ip.ipv4_mapped:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network((ip, 64), strict=False))
    return str(ip)


def login_keys(username: str, host: Optional[str]) -> List[Tuple[Key, int]]:
    user, address = username[:64], client_address(host)
    return [(("pair", user, address), MAX_PER_USER_AND_ADDRESS),
            (("address", address), MAX_PER_ADDRESS),
            (("user", user), MAX_PER_USER)]


def password_change_keys(user_id: str) -> List[Tuple[Key, int]]:
    return [(("change", user_id), MAX_PER_USER_AND_ADDRESS)]


def _live(key: Key, now: float) -> Deque[float]:
    q = _failures.get(key)
    if q is None:
        return deque()
    while q and q[0] <= now - WINDOW_SECONDS:
        q.popleft()
    if not q:
        _failures.pop(key, None)
    return q


def begin(keys: List[Tuple[Key, int]]) -> int:
    """Count an attempt. 0 = go on; else the seconds to wait (nothing counted)."""
    now = _now()
    wait = 0.0
    for key, limit in keys:
        q = _live(key, now)
        if len(q) >= limit:
            wait = max(wait, q[-limit] + WINDOW_SECONDS - now)
    if wait > 0:
        return int(wait) + 1
    if len(_failures) >= MAX_KEYS:
        for key in list(_failures):
            _live(key, now)
        while len(_failures) >= MAX_KEYS:  # still full: the oldest keys go
            _failures.pop(next(iter(_failures)))
    for key, _limit in keys:
        _failures.setdefault(key, deque()).append(now)
    return 0


def succeeded(keys: List[Tuple[Key, int]]) -> None:
    """The password was right: this attempt was no failure, and the first
    (narrowest) window starts over. The wider ones keep other failures, or one
    account's own logins would reset the count of an attack running beside them."""
    for i, (key, _limit) in enumerate(keys):
        q = _failures.get(key)
        if not q:
            continue
        if i == 0:
            q.clear()
        else:
            q.pop()
        if not q:
            _failures.pop(key, None)


def reset() -> None:
    _failures.clear()
