"""
Javis tables: the event inbox, the owner's notices and a small key/value state.

Schema lives in `db.init_db` (one place for every table); this module is the
data access. Every connection goes through `db._connect()` (foreign keys ON).
See docs/architecture/javis.md.
"""

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import aiosqlite

from core.db import _SNIPPET_BEFORE, _SNIPPET_LEN, _connect, _like_pattern, _snippet

RESTARTED = "interrupted: the backend restarted during the turn"
EVENT_COLUMNS = ("id, owner, source, kind, payload, dedup_key, status, attempts, error, "
                 "created_at, claimed_at, finished_at")


def _now_dt() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _now() -> str:
    # Same fixed `+00:00` text form as scheduler.to_iso: compared as text.
    return _now_dt().isoformat()


def _event_row(row) -> Dict[str, Any]:
    d = dict(row)
    try:
        d["payload"] = json.loads(d.get("payload") or "{}")
    except (json.JSONDecodeError, TypeError):
        d["payload"] = {}
    if not isinstance(d["payload"], dict):
        d["payload"] = {}
    return d


# ── state ────────────────────────────────────────────────────────────────

async def get_state(key: str) -> Optional[str]:
    async with _connect() as db:
        cursor = await db.execute("SELECT value FROM javis_state WHERE key = ?", (key,))
        row = await cursor.fetchone()
    return row[0] if row else None


async def set_state(key: str, value: str) -> None:
    async with _connect() as db:
        await db.execute(
            "INSERT INTO javis_state (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (key, value, _now()))
        await db.commit()


async def delete_state(key: str) -> None:
    async with _connect() as db:
        await db.execute("DELETE FROM javis_state WHERE key = ?", (key,))
        await db.commit()


async def states_with_prefix(prefix: str) -> List[Tuple[str, str]]:
    """(key, value) of every state whose key starts with `prefix`."""
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT key, value FROM javis_state WHERE substr(key, 1, ?) = ? ORDER BY key",
            (len(prefix), prefix))
        return [(r[0], r[1]) for r in await cursor.fetchall()]


# ── events ───────────────────────────────────────────────────────────────

async def insert_event(owner: str, source: str, kind: str, payload: Dict[str, Any],
                       dedup_key: Optional[str] = None,
                       status: str = "pending") -> Optional[int]:
    """Queue one event. Returns its id, or None when `dedup_key` was already
    taken (the same timer fire arriving twice, e.g. replayed after a crash)."""
    async with _connect() as db:
        try:
            cursor = await db.execute(
                "INSERT INTO javis_events (owner, source, kind, payload, dedup_key, status, created_at, "
                "finished_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (owner, source, kind, json.dumps(payload, ensure_ascii=False), dedup_key, status,
                 _now(), _now() if status != "pending" else None))
        except aiosqlite.IntegrityError:
            return None
        await db.commit()
        return cursor.lastrowid


async def pending_owners() -> List[str]:
    """Owners with an event that may be handled now (not backing off)."""
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT DISTINCT owner FROM javis_events WHERE status = 'pending' "
            "AND (retry_at IS NULL OR retry_at <= ?) ORDER BY owner", (_now(),))
        return [r[0] for r in await cursor.fetchall()]


async def claim_pending(owner: str, limit: int, last_attempt: Optional[int] = None) -> List[Dict[str, Any]]:
    """Mark the owner's oldest pending events `claimed` (attempts + 1) and
    return them, those still backing off aside. An event on its
    `last_attempt` goes alone: one that breaks every turn must not take the
    others down with it. One transaction: a concurrent claim cannot take the same
    rows (there is one worker, but the guard is cheap)."""
    now = _now()
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cursor = await db.execute(
            f"SELECT {EVENT_COLUMNS} FROM javis_events WHERE owner = ? AND status = 'pending' "
            "AND (retry_at IS NULL OR retry_at <= ?) ORDER BY kind <> 'question', id LIMIT ?",
            (owner, now, max(1, int(limit))))
        rows = [_event_row(r) for r in await cursor.fetchall()]
        # A task's question goes first (the task waits) and alone: the turn
        # that may answer it holds nothing from a watch or another task
        # (javis.md §P3.39).
        if rows and rows[0]["kind"] == "question":
            rows = rows[:1]
        if last_attempt is not None:
            alone = [r["attempts"] + 1 >= last_attempt for r in rows]
            if rows and alone[0]:
                rows = rows[:1]
            elif any(alone):
                rows = rows[:alone.index(True)]
        if rows:
            ids = [r["id"] for r in rows]
            marks = ",".join("?" * len(ids))
            await db.execute(
                f"UPDATE javis_events SET status = 'claimed', claimed_at = ?, attempts = attempts + 1 "
                f"WHERE id IN ({marks})", (now, *ids))
        await db.commit()
    for r in rows:
        r["status"], r["claimed_at"], r["attempts"] = "claimed", now, r["attempts"] + 1
    return rows


async def finish_events(ids: List[int], status: str, error: Optional[str] = None) -> None:
    if not ids:
        return
    marks = ",".join("?" * len(ids))
    async with _connect() as db:
        await db.execute(
            f"UPDATE javis_events SET status = ?, error = ?, finished_at = ? WHERE id IN ({marks})",
            (status, error, _now(), *ids))
        await db.commit()


async def unclaim_events(ids: List[int]) -> None:
    """Claimed but not tried (the main line was busy): as if never claimed."""
    if not ids:
        return
    async with _connect() as db:
        await db.execute(
            "UPDATE javis_events SET status = 'pending', attempts = MAX(0, attempts - 1) "
            f"WHERE id IN ({','.join('?' * len(ids))}) AND status = 'claimed'", ids)
        await db.commit()


async def release_events(ids: List[int], max_attempts: int, error: str,
                         delays: Tuple[int, ...] = ()) -> List[Dict[str, Any]]:
    """Put claimed events back for another try — or fail those that have
    used up their attempts (a turn that keeps dying must not loop forever);
    returns the failed ones. `delays`: seconds to wait after the 1st, 2nd, …
    attempt (the last one repeats)."""
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        for i, delay in enumerate(delays):
            at = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()
            op = ">=" if i == len(delays) - 1 else "="
            await db.execute(f"UPDATE javis_events SET retry_at = ? WHERE id IN ({marks}) AND attempts {op} ?",
                             (at, *ids, i + 1))
        cursor = await db.execute(
            f"SELECT {EVENT_COLUMNS} FROM javis_events WHERE id IN ({marks}) AND status = 'claimed' AND attempts >= ?",
            (*ids, max_attempts))
        failed = [_event_row(r) for r in await cursor.fetchall()]
        await db.execute(
            f"UPDATE javis_events SET status = 'failed', error = ?, finished_at = ? "
            f"WHERE id IN ({marks}) AND attempts >= ?", (error, _now(), *ids, max_attempts))
        await db.execute(
            f"UPDATE javis_events SET status = 'pending', error = ? "
            f"WHERE id IN ({marks}) AND status = 'claimed'", (error, *ids))
        await db.commit()
    return failed


async def requeue_interrupted(max_attempts: int, failed: Optional[List[Dict[str, Any]]] = None) -> int:
    """At boot: events a dead process had claimed go back to pending (or are
    failed when out of attempts). Runs are process-local, so a claimed event
    found at boot belongs to a turn that no longer exists. `failed` collects
    those out of attempts."""
    async with _connect() as db:
        cursor = await db.execute("SELECT id FROM javis_events WHERE status = 'claimed'")
        ids = [r[0] for r in await cursor.fetchall()]
    gone = await release_events(ids, max_attempts, RESTARTED)
    if failed is not None:
        failed += gone
    return len(ids)


async def list_events(owner: str, limit: int = 50) -> List[Dict[str, Any]]:
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT {EVENT_COLUMNS} FROM javis_events WHERE owner = ? ORDER BY id DESC LIMIT ?",
            (owner, limit))
        return [_event_row(r) for r in await cursor.fetchall()]


# ── notifications ────────────────────────────────────────────────────────

NOTICE_SOURCES = ("typed", "event", "task")
FEEDBACK_VALUES = ("useful", "unwanted")
NOTICE_COLUMNS = ("id, text, conversation_id, created_at, read_at, files, "
                  "feedback, feedback_note, feedback_at, source")


async def add_notification(owner: str, text: str, conversation_id: Optional[str],
                           files: Optional[List[Dict[str, str]]] = None,
                           source: Optional[str] = None) -> int:
    async with _connect() as db:
        cursor = await db.execute(
            "INSERT INTO javis_notifications (owner, text, conversation_id, created_at, files, source) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (owner, text, conversation_id, _now(), json.dumps(files or [], ensure_ascii=False),
             source if source in NOTICE_SOURCES else None))
        await db.commit()
        return cursor.lastrowid


async def list_notifications(owner: str, unread_only: bool = False, limit: int = 50,
                             before_id: Optional[int] = None) -> List[Dict[str, Any]]:
    where = "owner = ?" + (" AND read_at IS NULL" if unread_only else "")
    args: List[Any] = [owner]
    if before_id is not None:
        where += " AND id < ?"
        args.append(before_id)
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT {NOTICE_COLUMNS} FROM javis_notifications "
            f"WHERE {where} ORDER BY id DESC LIMIT ?", (*args, limit))
        rows = [dict(r) for r in await cursor.fetchall()]
    for r in rows:
        try:
            r["files"] = json.loads(r.get("files") or "[]")
        except ValueError:
            r["files"] = []
    return rows


async def count_unread_notifications(owner: str) -> int:
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT COUNT(*) FROM javis_notifications WHERE owner = ? AND read_at IS NULL", (owner,))
        return (await cursor.fetchone())[0]


async def mark_notifications_read(owner: str, ids: Optional[List[int]] = None) -> int:
    """Mark the given notices (or all of them) read. Returns how many changed."""
    args: List[Any] = [_now(), owner]
    clause = ""
    if ids is not None:
        if not ids:
            return 0
        clause = f" AND id IN ({','.join('?' * len(ids))})"
        args += ids
    async with _connect() as db:
        cursor = await db.execute(
            f"UPDATE javis_notifications SET read_at = ? WHERE owner = ? AND read_at IS NULL{clause}", args)
        await db.commit()
        return cursor.rowcount


# ── Notice feedback (javis.md §P3.24) ────────────────────────────────────

async def set_notification_feedback(owner: str, notice_id: int, feedback: Optional[str],
                                    note: Optional[str]) -> Optional[Dict[str, Any]]:
    """Rate one of the owner's notices (None clears it). Returns the row, or
    None when it is not theirs."""
    if feedback is not None and feedback not in FEEDBACK_VALUES:
        raise ValueError(f"feedback must be one of {FEEDBACK_VALUES} or null")
    note = " ".join(str(note or "").split()) or None
    if feedback is None:
        note = None
    async with _connect() as db:
        cursor = await db.execute(
            "UPDATE javis_notifications SET feedback = ?, feedback_note = ?, feedback_at = ? "
            "WHERE id = ? AND owner = ?",
            # Microseconds, like messages.created_at: the turn context compares
            # the two (javis._feedback_lines), and a whole second can invert them.
            (feedback, note, datetime.now(timezone.utc).isoformat() if feedback else None, notice_id, owner))
        await db.commit()
        if not cursor.rowcount:
            return None
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(f"SELECT {NOTICE_COLUMNS} FROM javis_notifications WHERE id = ?", (notice_id,))
        row = dict(await cursor.fetchone())
    row["files"] = json.loads(row.get("files") or "[]")
    return row


async def recent_feedback(owner: str, limit: int = 200) -> List[Dict[str, Any]]:
    """Rated notices, the most recently rated first."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT {NOTICE_COLUMNS} FROM javis_notifications WHERE owner = ? AND feedback IS NOT NULL "
            "ORDER BY feedback_at DESC, id DESC LIMIT ?", (owner, limit))
        return [dict(r) for r in await cursor.fetchall()]


async def notification_stats(owner: str, since: str) -> Dict[str, int]:
    """Notices sent since `since` (ISO), by rating: the flywheel's one line."""
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT COUNT(*), SUM(feedback = 'useful'), SUM(feedback = 'unwanted') "
            "FROM javis_notifications WHERE owner = ? AND created_at >= ?", (owner, since))
        total, useful, unwanted = await cursor.fetchone()
    total, useful, unwanted = int(total or 0), int(useful or 0), int(unwanted or 0)
    return {"sent": total, "useful": useful, "unwanted": unwanted, "unrated": total - useful - unwanted}


async def last_completed_turn_start(conversation_id: str) -> Optional[str]:
    """When the newest turn of a conversation that answered (an assistant row
    without `error`) began: its user row's created_at. None before the first."""
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT id FROM messages WHERE conversation_id = ? AND role = 'assistant' AND error IS NULL "
            "ORDER BY id DESC LIMIT 1", (conversation_id,))
        row = await cursor.fetchone()
        if not row:
            return None
        cursor = await db.execute(
            "SELECT created_at FROM messages WHERE conversation_id = ? AND role = 'user' AND id < ? "
            "ORDER BY id DESC LIMIT 1", (conversation_id, row[0]))
        row = await cursor.fetchone()
    return row[0] if row else None


async def task_rows_since(owner: str, since: Optional[str]) -> List[Dict[str, Any]]:
    """The messages of the owner's task conversations that have anything newer
    than `since` (ISO; None: ever) — whole conversations, oldest first, with
    `segments` / `files_url` only on the newer rows."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT m.id, m.conversation_id, c.javis_task_id AS task_id, m.role, m.source, m.error, m.created_at, "
            "substr(m.content, 1, 600) AS content, "
            "CASE WHEN m.created_at > ?1 THEN m.segments END AS segments, "
            "CASE WHEN m.created_at > ?1 THEN m.files_url END AS files_url "
            "FROM conversations c JOIN messages m ON m.conversation_id = c.id "
            "WHERE c.user_id = ?2 AND c.javis_task_id IS NOT NULL AND EXISTS "
            "(SELECT 1 FROM messages n WHERE n.conversation_id = c.id AND n.created_at > ?1) "
            "ORDER BY m.conversation_id, m.id", (since or "", owner))
        return [dict(r) for r in await cursor.fetchall()]


# ── Web Push subscriptions (javis_push.py, javis.md §P3.23) ──────────────

async def upsert_push_subscription(owner: str, endpoint: str, p256dh: str, auth: str,
                                   user_agent: str, cap: int) -> None:
    """Save a browser's subscription (by endpoint: one that logs into another
    account moves to it), then keep the owner's `cap` most recently seen."""
    now = _now()
    async with _connect() as db:
        await db.execute(
            "INSERT INTO javis_push_subscriptions (owner, endpoint, p256dh, auth, user_agent, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(endpoint) DO UPDATE SET "
            "owner = excluded.owner, p256dh = excluded.p256dh, auth = excluded.auth, "
            "user_agent = excluded.user_agent, updated_at = excluded.updated_at, failures = 0",
            (owner, endpoint, p256dh, auth, user_agent[:300], now, now))
        await db.execute(
            "DELETE FROM javis_push_subscriptions WHERE owner = ? AND id NOT IN ("
            "SELECT id FROM javis_push_subscriptions WHERE owner = ? ORDER BY updated_at DESC, id DESC LIMIT ?)",
            (owner, owner, max(1, cap)))
        await db.commit()


async def list_push_subscriptions(owner: str) -> List[Dict[str, Any]]:
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT id, owner, endpoint, p256dh, auth, user_agent, created_at, updated_at, last_ok_at, failures "
            "FROM javis_push_subscriptions WHERE owner = ? ORDER BY id", (owner,))
        return [dict(r) for r in await cursor.fetchall()]


async def count_push_subscriptions(owner: str) -> int:
    async with _connect() as db:
        cursor = await db.execute("SELECT COUNT(*) FROM javis_push_subscriptions WHERE owner = ?", (owner,))
        return (await cursor.fetchone())[0]


async def delete_push_subscription(owner: str, endpoint: str) -> int:
    async with _connect() as db:
        cursor = await db.execute(
            "DELETE FROM javis_push_subscriptions WHERE owner = ? AND endpoint = ?", (owner, endpoint))
        await db.commit()
        return cursor.rowcount


async def delete_push_subscriptions_of(owner: str) -> int:
    async with _connect() as db:
        cursor = await db.execute("DELETE FROM javis_push_subscriptions WHERE owner = ?", (owner,))
        await db.commit()
        return cursor.rowcount


async def delete_push_subscription_by_id(sub_id: int) -> None:
    async with _connect() as db:
        await db.execute("DELETE FROM javis_push_subscriptions WHERE id = ?", (sub_id,))
        await db.commit()


async def push_ok(sub_id: int) -> None:
    async with _connect() as db:
        await db.execute(
            "UPDATE javis_push_subscriptions SET last_ok_at = ?, failures = 0 WHERE id = ?", (_now(), sub_id))
        await db.commit()


async def push_failed(sub_id: int, max_failures: int) -> None:
    """Count a failed delivery; a subscription that keeps failing is dropped
    (a revoked key, a service that changed its mind) — the browser re-sends a
    live one on its next visit."""
    async with _connect() as db:
        await db.execute("UPDATE javis_push_subscriptions SET failures = failures + 1 WHERE id = ?", (sub_id,))
        await db.execute("DELETE FROM javis_push_subscriptions WHERE id = ? AND failures >= ?",
                         (sub_id, max_failures))
        await db.commit()


async def agent_followups(owner: str) -> List[Dict[str, Any]]:
    """The follow-ups Javis set for itself (`dra-later`) that have not fired."""
    from core.db import _TASK_COLUMNS, _task_row
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT {_TASK_COLUMNS} FROM scheduled_tasks WHERE user_id = ? AND created_by = 'agent' "
            "AND enabled = 1 AND next_run_at IS NOT NULL ORDER BY next_run_at", (owner,))
        return [_task_row(r) for r in await cursor.fetchall()]


# ── watches (dra-watch) ──────────────────────────────────────────────────

WATCH_COLUMNS = ("id, owner, note, kind, url, extract, condition, interval_seconds, once, status, state, "
                 "next_check_at, last_checked_at, last_value, last_error, errors, triggers, "
                 "last_triggered_at, created_at")


def _watch_row(row) -> Dict[str, Any]:
    d = dict(row)
    for key in ("extract", "condition", "state"):
        try:
            d[key] = json.loads(d.get(key) or "{}")
        except (json.JSONDecodeError, TypeError):
            d[key] = {}
    d["once"] = bool(d.get("once"))
    return d


async def add_watch(w: Dict[str, Any]) -> Dict[str, Any]:
    async with _connect() as db:
        await db.execute(
            f"INSERT INTO javis_watches ({WATCH_COLUMNS}) VALUES ({','.join('?' * 19)})",
            (w["id"], w["owner"], w["note"], w["kind"], w["url"], json.dumps(w["extract"], ensure_ascii=False),
             json.dumps(w["condition"], ensure_ascii=False), w["interval_seconds"], 1 if w.get("once") else 0,
             "active", json.dumps(w.get("state") or {}, ensure_ascii=False), w["next_check_at"],
             w.get("last_checked_at"), w.get("last_value"), None, 0, 0, None, _now()))
        await db.commit()
    return await get_watch(w["id"])


async def get_watch(watch_id: str) -> Optional[Dict[str, Any]]:
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(f"SELECT {WATCH_COLUMNS} FROM javis_watches WHERE id = ?", (watch_id,))
        row = await cursor.fetchone()
    return _watch_row(row) if row else None


async def list_watches(owner: str, active_only: bool = True) -> List[Dict[str, Any]]:
    where = "owner = ?" + (" AND status = 'active'" if active_only else "")
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT {WATCH_COLUMNS} FROM javis_watches WHERE {where} ORDER BY created_at", (owner,))
        return [_watch_row(r) for r in await cursor.fetchall()]


async def due_watches(now_iso: str, limit: int = 50) -> List[Dict[str, Any]]:
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT {WATCH_COLUMNS} FROM javis_watches WHERE status = 'active' AND next_check_at <= ? "
            "ORDER BY next_check_at LIMIT ?", (now_iso, limit))
        return [_watch_row(r) for r in await cursor.fetchall()]


async def next_watch_due() -> Optional[str]:
    async with _connect() as db:
        cursor = await db.execute("SELECT MIN(next_check_at) FROM javis_watches WHERE status = 'active'")
        row = await cursor.fetchone()
    return row[0] if row else None


_WATCH_UPDATABLE = {"state", "next_check_at", "last_checked_at", "last_value", "last_error", "errors",
                    "triggers", "last_triggered_at", "status"}


async def update_watch(watch_id: str, **fields) -> None:
    sets, args = [], []
    for k, v in fields.items():
        if k not in _WATCH_UPDATABLE:
            raise ValueError(f"not updatable: {k}")
        if k == "state":
            v = json.dumps(v, ensure_ascii=False)
        sets.append(f"{k} = ?")
        args.append(v)
    if not sets:
        return
    async with _connect() as db:
        await db.execute(f"UPDATE javis_watches SET {', '.join(sets)} WHERE id = ?", (*args, watch_id))
        await db.commit()


async def delete_watch(watch_id: str) -> None:
    async with _connect() as db:
        await db.execute("DELETE FROM javis_watches WHERE id = ?", (watch_id,))
        await db.commit()


# ── tasks (dra-task, javis_tasks.py) ─────────────────────────────────────

TASK_COLUMNS = ("id, owner, conversation_id, title, brief, project_id, full_access, status, summary, "
                "files, error, created_at, started_at, finished_at, seen_at, pending_message, pending_access, retries, "
                "model_name, reasoning_effort")
TASK_LIVE = ("queued", "running")


def _task_row(row) -> Dict[str, Any]:
    d = dict(row)
    d["full_access"] = bool(d.get("full_access"))
    try:
        d["files"] = json.loads(d.get("files") or "[]")
    except (json.JSONDecodeError, TypeError):
        d["files"] = []
    if not isinstance(d["files"], list):
        d["files"] = []
    return d


async def create_task(task_id: str, owner: str, title: str, brief: str,
                      project_id: Optional[str], full_access: bool,
                      model_name: Optional[str] = None, reasoning_effort: Optional[str] = None) -> Dict[str, Any]:
    async with _connect() as db:
        await db.execute(
            "INSERT INTO javis_tasks (id, owner, title, brief, project_id, full_access, status, created_at, "
            "model_name, reasoning_effort) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?)",
            (task_id, owner, title, brief, project_id, int(bool(full_access)), _now(),
             model_name, reasoning_effort))
        await db.commit()
    return await get_task(task_id)


async def get_task(task_id: str) -> Optional[Dict[str, Any]]:
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(f"SELECT {TASK_COLUMNS} FROM javis_tasks WHERE id = ?", (task_id,))
        row = await cursor.fetchone()
    return _task_row(row) if row else None


def _task_where(owner: str, statuses: Optional[List[str]], q: str = ""):
    where, args = "owner = ?", [owner]
    if statuses:
        where += f" AND status IN ({', '.join('?' * len(statuses))})"
        args += list(statuses)
    if q:
        # The 后台 page's search (javis.md §P3.40): what a person remembers of
        # a task. LIKE and no `segments`, as in db.search_conversations.
        p = _like_pattern(q)
        where += (" AND (title LIKE ? ESCAPE '\\' OR brief LIKE ? ESCAPE '\\' OR summary LIKE ? ESCAPE '\\' "
                  "OR error LIKE ? ESCAPE '\\' "
                  "OR EXISTS (SELECT 1 FROM json_each(CASE WHEN json_valid(files) THEN files ELSE '[]' END) f "
                  "WHERE f.value LIKE ? ESCAPE '\\') "
                  "OR EXISTS (SELECT 1 FROM messages m WHERE m.conversation_id = javis_tasks.conversation_id "
                  "AND m.role IN ('user', 'assistant') AND m.content LIKE ? ESCAPE '\\'))")
        args += [p] * 6
    return where, args


async def list_tasks(owner: str, statuses: Optional[List[str]] = None,
                     limit: int = 50, offset: int = 0, q: str = "") -> List[Dict[str, Any]]:
    """Newest first. `statuses` filters (e.g. queued + running), `q` searches."""
    where, args = _task_where(owner, statuses, q)
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT {TASK_COLUMNS} FROM javis_tasks WHERE {where} "
            "ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?", (*args, limit, offset))
        return [_task_row(r) for r in await cursor.fetchall()]


async def count_tasks_in(owner: str, statuses: Optional[List[str]] = None, q: str = "") -> int:
    where, args = _task_where(owner, statuses, q)
    async with _connect() as db:
        cursor = await db.execute(f"SELECT COUNT(*) FROM javis_tasks WHERE {where}", args)
        return (await cursor.fetchone())[0]


async def task_message_hits(conversation_ids: List[str], q: str) -> Dict[str, Dict[str, Any]]:
    """{conversation: its newest message containing `q`}: role, the text around
    the match, and the turn it is in (0-based, for the client's jump)."""
    if not conversation_ids or not q:
        return {}
    marks = ", ".join("?" * len(conversation_ids))
    async with _connect() as db:
        cursor = await db.execute(
            f"""SELECT h.conversation_id, h.role, h.frag, h.start, h.total,
                       (SELECT COUNT(*) FROM messages u WHERE u.conversation_id = h.conversation_id
                         AND u.role = 'user' AND u.id <= h.id) - 1
                  FROM (SELECT m.id, m.conversation_id, m.role, length(m.content) AS total,
                               MAX(instr(lower(m.content), lower(?1)) - {_SNIPPET_BEFORE}, 1) AS start,
                               substr(m.content, MAX(instr(lower(m.content), lower(?1)) - {_SNIPPET_BEFORE}, 1),
                                      {_SNIPPET_LEN}) AS frag,
                               ROW_NUMBER() OVER (PARTITION BY m.conversation_id ORDER BY m.id DESC) AS rn
                          FROM messages m WHERE m.role IN ('user', 'assistant') AND m.content LIKE ?2 ESCAPE '\\'
                           AND m.conversation_id IN ({marks})) h
                 WHERE h.rn = 1""", (q, _like_pattern(q), *conversation_ids))
        return {cid: {"role": role, "turn": max(int(turn), 0),
                      "text": _snippet(frag or "", start > 1, start - 1 + len(frag or "") < total)}
                for cid, role, frag, start, total, turn in await cursor.fetchall()}


async def strip_tasks(owner: str, since_iso: str, limit: int) -> List[Dict[str, Any]]:
    """The main line's strip: live tasks, and ended ones that finished since
    `since_iso` or were never opened. Newest first."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT {TASK_COLUMNS} FROM javis_tasks WHERE owner = ? AND ("
            "status IN ('queued', 'running') OR finished_at >= ? OR seen_at IS NULL) "
            "ORDER BY created_at DESC, rowid DESC LIMIT ?", (owner, since_iso, limit))
        return [_task_row(r) for r in await cursor.fetchall()]


async def count_tasks(owner: str, status: str) -> int:
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT COUNT(*) FROM javis_tasks WHERE owner = ? AND status = ?", (owner, status))
        return (await cursor.fetchone())[0]


async def count_unseen_ended(owner: str) -> int:
    """Ended tasks whose result the owner has not opened yet."""
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT COUNT(*) FROM javis_tasks WHERE owner = ? AND status NOT IN ('queued', 'running') "
            "AND seen_at IS NULL", (owner,))
        return (await cursor.fetchone())[0]


async def oldest_queued(owner: str) -> Optional[Dict[str, Any]]:
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT {TASK_COLUMNS} FROM javis_tasks WHERE owner = ? AND status = 'queued' "
            "ORDER BY created_at, rowid LIMIT 1", (owner,))
        row = await cursor.fetchone()
    return _task_row(row) if row else None


_TASK_UPDATABLE = {"conversation_id", "status", "summary", "files", "error", "started_at",
                   "finished_at", "seen_at", "pending_message", "pending_access", "retries"}


async def update_task(task_id: str, **fields) -> None:
    sets, args = [], []
    for k, v in fields.items():
        if k not in _TASK_UPDATABLE:
            raise ValueError(f"not updatable: {k}")
        if k == "files":
            v = json.dumps(v, ensure_ascii=False)
        sets.append(f"{k} = ?")
        args.append(v)
    if not sets:
        return
    async with _connect() as db:
        await db.execute(f"UPDATE javis_tasks SET {', '.join(sets)} WHERE id = ?", (*args, task_id))
        await db.commit()


async def mark_tasks_seen(owner: str, ids: Optional[List[str]] = None) -> None:
    """The owner looked at these finished tasks (all finished ones when None)."""
    where, args = "owner = ? AND seen_at IS NULL AND status NOT IN ('queued', 'running')", [owner]
    if ids is not None:
        if not ids:
            return
        where += f" AND id IN ({', '.join('?' * len(ids))})"
        args += list(ids)
    async with _connect() as db:
        await db.execute(f"UPDATE javis_tasks SET seen_at = ? WHERE {where}", (_now(), *args))
        await db.commit()


async def last_user_source(conversation_id: str) -> Optional[str]:
    """`messages.source` of a conversation's newest user row: 'event' for a
    main-line event turn, None for a typed one. One run at a time per
    conversation, so during a turn this is that turn's own origin."""
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT source FROM messages WHERE conversation_id = ? AND role = 'user' "
            "ORDER BY id DESC LIMIT 1", (conversation_id,))
        row = await cursor.fetchone()
    return row[0] if row else None
