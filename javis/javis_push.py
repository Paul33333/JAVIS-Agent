"""
Web Push for Javis notices (javis.md §P3.23).

Every `dra-notify` notice is posted, encrypted end to end (RFC 8291,
aes128gcm), to each push subscription the owner's browsers registered. The
browser's push service (FCM, Apple, Mozilla, WNS) hands it to Javis's service
worker (`frontend/public/sw.js`), which shows it unless a Javis window has the
focus — so it reaches the owner with every tab closed. The push service sees
only the size and the timing.

- **VAPID keys** (RFC 8292) are made on first use and kept in
  `config.javis_vapid_key_file` (0600, git-ignored), on the host only.
- **The endpoint is a URL the client gave us and the server POSTs to:** it
  must be https on a known push service host (`endpoint_allowed`, checked at
  subscribe and again at send), passes `_assert_fetchable`, and redirects are
  not followed.
- `http_ece` (encryption) and `py_vapid` (the signed header) are Mozilla's
  reference code, built on `cryptography`; the POST is ours (httpx), so the
  libraries never open a connection.
- Sending never fails the caller: 404 / 410 drop the subscription, other
  failures are counted and a subscription that keeps failing is dropped.
"""

import asyncio
import base64
import json
import os
import re
import threading
import time
from typing import Any, Dict, Optional, Set
from urllib.parse import urlsplit

import httpx

from core.config import config, logger
from javis import javis_db

# Push services' endpoint hosts: an exact name, or a suffix starting with ".".
PUSH_HOSTS = (
    "fcm.googleapis.com",                   # Chrome, Edge (Chromium), Brave, Opera
    "updates.push.services.mozilla.com",    # Firefox
    ".push.apple.com",                      # Safari (web.push.apple.com)
    ".notify.windows.com",                  # legacy Edge / WNS
)
ENDPOINT_MAX_CHARS = 2048
GONE = (404, 410)   # the subscription expired or was revoked

_vapid = None
_vapid_lock = threading.Lock()
_tasks: Set[asyncio.Task] = set()


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


_B64URL_RE = re.compile(r"[A-Za-z0-9_-]*={0,2}")


def _b64url_decode(s: str) -> bytes:
    """Strict: urlsafe_b64decode itself skips characters it does not know."""
    s = str(s).strip()
    if not _B64URL_RE.fullmatch(s):
        raise ValueError("not base64url")
    s = s.rstrip("=")
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


# ── keys ─────────────────────────────────────────────────────────────────

def _load_vapid():
    """The deployment's VAPID key, made on first use (blocking: file I/O)."""
    global _vapid
    from py_vapid import Vapid
    with _vapid_lock:
        if _vapid is not None:
            return _vapid
        path = config.javis_vapid_key_file
        if os.path.exists(path):
            v = Vapid.from_file(path)
        else:
            v = Vapid()
            v.generate_keys()
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            tmp = f"{path}.{os.getpid()}.tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(v.private_pem())
            os.replace(tmp, path)
            logger.info(f"Javis push: made a VAPID key at {path}")
        _vapid = v
        return v


def public_key() -> str:
    """The application server key the browser subscribes with: the raw
    uncompressed P-256 point, base64url (blocking on first use)."""
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    return _b64url(_load_vapid().public_key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint))


def _reset_for_tests() -> None:
    global _vapid
    with _vapid_lock:
        _vapid = None


# ── subscriptions ────────────────────────────────────────────────────────

def endpoint_allowed(url: str) -> bool:
    """https on a known push service, default port, no credentials."""
    if not isinstance(url, str) or len(url) > ENDPOINT_MAX_CHARS:
        return False
    try:
        p = urlsplit(url)
        port = p.port
    except ValueError:
        return False
    host = (p.hostname or "").lower()
    if p.scheme != "https" or not host or p.username or p.password or port not in (None, 443):
        return False
    return any(host.endswith(h) if h.startswith(".") else host == h for h in PUSH_HOSTS)


def check_subscription(endpoint: str, p256dh: str, auth: str) -> Optional[str]:
    """None when usable, else why not (a client error)."""
    if not endpoint_allowed(endpoint):
        return "endpoint is not a known push service"
    try:
        key = _b64url_decode(p256dh)
        secret = _b64url_decode(auth)
    except (ValueError, TypeError):
        return "keys are not base64url"
    if len(key) != 65 or key[0] != 4:
        return "p256dh is not an uncompressed P-256 point"
    if len(secret) != 16:
        return "auth is not 16 bytes"
    return None


# ── sending ──────────────────────────────────────────────────────────────

def payload(notice_id: int, text: str, conversation_id: Optional[str]) -> bytes:
    body = " ".join(str(text).split())
    limit = config.javis_push_body_max_chars
    if len(body) > limit:
        body = body[:limit - 1] + "…"
    url = f"/chat/{conversation_id}" if conversation_id else "/"
    return json.dumps({"id": notice_id, "title": "Javis", "body": body, "url": url},
                      ensure_ascii=False).encode()


def encrypt(data: bytes, p256dh: str, auth: str) -> bytes:
    """RFC 8291 aes128gcm: a fresh server key and salt per message; the
    salt and the key ride the body's header (blocking: EC math)."""
    import http_ece
    from cryptography.hazmat.primitives.asymmetric import ec
    server_key = ec.generate_private_key(ec.SECP256R1())
    return http_ece.encrypt(
        data, salt=os.urandom(16), private_key=server_key,
        dh=_b64url_decode(p256dh), auth_secret=_b64url_decode(auth),
        version="aes128gcm")   # keyid: http_ece puts the server's public key there


def headers(endpoint: str) -> Dict[str, str]:
    """The VAPID Authorization header for this push service, plus the
    delivery headers (blocking: signs)."""
    p = urlsplit(endpoint)
    claims = {"aud": f"{p.scheme}://{p.netloc}",
              "exp": int(time.time()) + 12 * 3600,
              "sub": config.javis_push_contact}
    h = dict(_load_vapid().sign(claims))
    h.update({"Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream",
              "TTL": str(config.javis_push_ttl_seconds), "Urgency": "high"})
    return h


def _guard(url: str) -> None:
    from fastapi import HTTPException

    from routers.files import _assert_fetchable
    try:
        _assert_fetchable(url)
    except HTTPException as e:
        raise ValueError(str(e.detail))


async def _send_one(client: httpx.AsyncClient, sub: Dict[str, Any], data: bytes,
                    guarded: bool) -> None:
    endpoint = sub["endpoint"]
    host = urlsplit(endpoint).hostname
    if not endpoint_allowed(endpoint):
        await javis_db.delete_push_subscription_by_id(sub["id"])
        return
    try:
        if guarded:
            await asyncio.to_thread(_guard, endpoint)
        body, hdrs = await asyncio.to_thread(
            lambda: (encrypt(data, sub["p256dh"], sub["auth"]), headers(endpoint)))
        r = await client.post(endpoint, content=body, headers=hdrs)
    except Exception as e:
        logger.warning(f"Javis push to {host} failed: {type(e).__name__}: {e}")
        await javis_db.push_failed(sub["id"], config.javis_push_max_failures)
        return
    if r.status_code in GONE:
        logger.info(f"Javis push: {host} says the subscription is gone ({r.status_code}); dropped")
        await javis_db.delete_push_subscription_by_id(sub["id"])
    elif 200 <= r.status_code < 300:
        await javis_db.push_ok(sub["id"])
    else:
        logger.warning(f"Javis push to {host}: HTTP {r.status_code} {r.text[:200]!r}")
        await javis_db.push_failed(sub["id"], config.javis_push_max_failures)


async def send(owner: str, notice_id: int, text: str, conversation_id: Optional[str],
               transport: Optional[httpx.AsyncBaseTransport] = None) -> int:
    """Post one notice to every subscription of the owner. Returns how many
    were tried. Never raises."""
    try:
        subs = await javis_db.list_push_subscriptions(owner)
        if not subs:
            return 0
        data = payload(notice_id, text, conversation_id)
        kw: Dict[str, Any] = {"timeout": config.javis_push_timeout_seconds, "follow_redirects": False}
        if transport is not None:
            kw["transport"] = transport
        async with httpx.AsyncClient(**kw) as client:
            await asyncio.gather(*(_send_one(client, s, data, transport is None) for s in subs))
        return len(subs)
    except Exception as e:
        logger.warning(f"Javis push: {type(e).__name__}: {e}")
        return 0


def send_soon(owner: str, notice_id: int, text: str, conversation_id: Optional[str]) -> None:
    """Fire and forget (kept referenced until done)."""
    task = asyncio.get_running_loop().create_task(send(owner, notice_id, text, conversation_id))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)

