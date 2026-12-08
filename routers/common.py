"""
Shared guards and helpers for the routers: ownership (`_owns`, `_owned_conversation`),
live-event notification, OSS URL checks, and small blocking-I/O helpers.
"""

import json
import os
from datetime import datetime
from typing import Dict, List, Optional
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from fastapi import Depends, HTTPException

from core import user_events
from core.auth import get_api_or_jwt_user
from core.config import config
from core.db import first_user_id, get_conversation, get_user_by_id


def _owns(conv: dict, user_id: str) -> bool:
    """Ownership rule for every conversation-scoped endpoint.

    A JWT user sees only rows carrying their own user_id — including NOT rows
    with no owner at all: the old `conv.get("user_id") and …` guard let any
    logged-in user read, run, rename and delete every API-created or pre-auth
    conversation. The API-key user (`"api"`) sees exactly those owner-less rows
    and no account's: it used to see everything, and the key was in the web
    bundle, so anyone who opened the login page could read every conversation.
    """
    owner = conv.get("user_id")
    if user_id == "api":
        return owner is None
    return owner is not None and owner == user_id


async def _admin_predicate():
    """The admin rule as a function of a user row: named in DRA_ADMIN_USERNAMES,
    or, when none are named, the deployment's first account. Derived rather than
    stored, so there is no privilege column for a bug to set; read from the DB
    row, never from the JWT's username."""
    if config.admin_usernames:
        return lambda user: user["username"] in config.admin_usernames
    first = await first_user_id()
    return lambda user: user["id"] == first


async def _is_admin(user: dict) -> bool:
    return (await _admin_predicate())(user)


async def require_admin(current: tuple = Depends(get_api_or_jwt_user)) -> tuple:
    """Admin endpoints: an admin account. Never the API key."""
    user = await get_user_by_id(current[0])
    if not user or not await _is_admin(user):
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return current


def _notify(owner: Optional[str], topic: str, ids: Optional[List[str]] = None) -> None:
    """Live-event invalidation: `owner`'s open tabs and devices re-read
    `topic` (see user_events). Call it after the write has committed."""
    user_events.publish(owner, topic, **({"ids": ids} if ids is not None else {}))


def _notify_conversations(convs: List[dict], inbox: bool = False) -> None:
    """One `conversations` event per owner. `inbox`: the change also reaches the
    scheduled-run inbox of any scheduled conversation among them (archive
    marks its runs read, delete unlinks them)."""
    by_owner: Dict[Optional[str], List[str]] = {}
    inbox_owners = set()
    for c in convs:
        by_owner.setdefault(c.get("user_id"), []).append(c["id"])
        if inbox and c.get("scheduled_task_id"):
            inbox_owners.add(c.get("user_id"))
    for owner, ids in by_owner.items():
        _notify(owner, "conversations", ids)
    for owner in inbox_owners:
        _notify(owner, "inbox")


def _own_oss_host() -> str:
    raw = config.oss_path
    netloc = urlparse(raw).netloc or raw.split("//", 1)[-1].strip("/")
    return f"{config.bucket_name}.{netloc}".lower()


def _is_own_oss_url(url) -> bool:
    """True only for http(s) URLs under our own OSS bucket host. Client-
    supplied file_urls flow into the messages table and the PUBLIC /share
    page — never fetched server-side, but restricted to our own host so the
    field can't be used to inject arbitrary links."""
    if not isinstance(url, str):
        return False
    p = urlparse(url.strip())
    return p.scheme in ("http", "https") and (p.hostname or "").lower() == _own_oss_host()


def _token_usage_json(tu) -> Optional[str]:
    """Serialize a run's token usage for the messages table, or None when the
    provider reported nothing — zero totals would just clutter the column."""
    if isinstance(tu, dict) and isinstance(tu.get("total_tokens"), (int, float)) and tu["total_tokens"] > 0:
        return json.dumps(tu)
    return None


async def _owned_conversation(conversation_id: str, current: tuple) -> dict:
    user_id, _username = current
    conv = await get_conversation(conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if not _owns(conv, user_id):
        raise HTTPException(status_code=404, detail="Conversation not found")
    return conv


def _owner_id_of(current: tuple) -> Optional[str]:
    """Row owner for a new row: the JWT user, or NULL for the API key."""
    user_id, _username = current
    return None if user_id == "api" else user_id


def _local_stamp(tz_name: str, fmt: str = "%m-%d %H:%M") -> str:
    try:
        return datetime.now(ZoneInfo(tz_name)).strftime(fmt)
    except Exception:
        return datetime.now().strftime(fmt)


def _write_bytes(path: str, content: bytes) -> None:
    with open(path, "wb") as f:
        f.write(content)


def _write_text(path: str, text: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def _read_text(path: str) -> str:
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def _remove_local_file(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def _json_field(value, default):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return default
    return default if value is None else value


def _server_history(rows: List[dict], max_chars: Optional[int] = None):
    """(history, prior_files) for a `continue` run, rebuilt from the DB the
    way the browser's buildHistory does: user rows + successful assistant
    answers (failed turns name files the next turn won't have), and the
    cumulative deliverables as the no-snapshot restore fallback.

    `max_chars` drops the OLDEST messages until the rest fit: history sits in
    the turn's head, which compaction never folds."""
    history: List[dict] = []
    prior_files: Dict[str, str] = {}
    for r in rows:
        if r["role"] == "user":
            history.append({"role": "user", "content": r["content"] or ""})
        elif r["role"] == "assistant" and not r.get("error"):
            if r["content"]:
                history.append({"role": "assistant", "content": r["content"]})
            try:
                files = json.loads(r.get("files_url") or "{}")
            except (json.JSONDecodeError, TypeError):
                files = {}
            if isinstance(files, dict):
                prior_files.update({k: v for k, v in files.items()
                                    if isinstance(k, str) and isinstance(v, str) and v})
    if max_chars is not None:
        total = sum(len(h["content"]) for h in history)
        while history and total > max_chars:
            total -= len(history.pop(0)["content"])
    return history, prior_files or None
