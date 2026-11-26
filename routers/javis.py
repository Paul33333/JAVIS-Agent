"""
Javis endpoints: the owner's main line, its notices (dra-notify) and the
status of the always-on machinery (worker, recent events) for the web UI.

Single owner: only the deployment's first account has a main line. Any other
account gets 404, so the endpoints say nothing about the owner.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from core import user_events
from core.auth import get_api_or_jwt_user
from core.config import config
from javis import javis, javis_db, javis_push

router = APIRouter()


async def _owner(current: tuple) -> str:
    user_id = current[0]
    owner = await javis.owner_id()
    if not owner or user_id != owner:
        raise HTTPException(status_code=404, detail="Not found")
    return owner


@router.get("/javis/status")
async def javis_status(current: tuple = Depends(get_api_or_jwt_user)):
    return await javis.status(await _owner(current))


@router.post("/javis/mainline")
async def javis_mainline(current: tuple = Depends(get_api_or_jwt_user)):
    """The main-line conversation (created on first use) — the web UI opens it."""
    owner = await _owner(current)
    conv = await javis.mainline(owner)
    await javis.ensure_persona(owner)
    return {"conversation_id": conv["id"]}


@router.get("/javis/notifications")
async def javis_notifications(unread: bool = True, limit: int = 50, before_id: Optional[int] = None,
                              current: tuple = Depends(get_api_or_jwt_user)):
    """Unread notices (the toasts), or with `unread=false` the whole history
    page by page (`before_id`) plus the last 30 days' ratings (§P3.24)."""
    owner = await _owner(current)
    limit = max(1, min(int(limit), 100))
    rows = await javis_db.list_notifications(owner, unread_only=unread, limit=limit + 1, before_id=before_id)
    out = {"notifications": rows[:limit], "has_more": len(rows) > limit}
    if not unread and before_id is None:
        since = (datetime.now(timezone.utc) - timedelta(days=30)).replace(microsecond=0).isoformat()
        out["stats"] = await javis_db.notification_stats(owner, since)
    return out


@router.get("/javis/notifications/{notice_id}")
async def javis_notification(notice_id: int, current: tuple = Depends(get_api_or_jwt_user)):
    """One notice (a click on an old system notification pins it, §P3.24)."""
    owner = await _owner(current)
    rows = await javis_db.list_notifications(owner, limit=1, before_id=notice_id + 1)
    if not rows or rows[0]["id"] != notice_id:
        raise HTTPException(status_code=404, detail="Not found")
    return {"notification": rows[0]}


class NoticeFeedback(BaseModel):
    feedback: Optional[str] = None    # useful | unwanted | None (clear)
    note: Optional[str] = None


@router.post("/javis/notifications/{notice_id}/feedback")
async def javis_notification_feedback(notice_id: int, body: NoticeFeedback,
                                      current: tuple = Depends(get_api_or_jwt_user)):
    """The owner rates a notice (javis.md §P3.24). Data only: Javis sees it
    in its next main-line turn's context; it never starts a turn."""
    owner = await _owner(current)
    if body.feedback is not None and body.feedback not in javis_db.FEEDBACK_VALUES:
        raise HTTPException(status_code=400, detail="feedback must be useful, unwanted or null")
    note = (body.note or "")[:config.javis_feedback_note_max_chars]
    row = await javis_db.set_notification_feedback(owner, notice_id, body.feedback, note)
    if row is None:
        raise HTTPException(status_code=404, detail="Not found")
    user_events.publish(owner, "javis")
    return {"notification": row}


class ReadNotifications(BaseModel):
    ids: Optional[List[int]] = None   # None: all of them


@router.post("/javis/notifications/read")
async def javis_notifications_read(body: ReadNotifications, current: tuple = Depends(get_api_or_jwt_user)):
    owner = await _owner(current)
    n = await javis_db.mark_notifications_read(owner, body.ids)
    if n:
        user_events.publish(owner, "javis")   # other tabs drop their badge too
    return {"marked": n}



# ── Web Push (javis_push.py, javis.md §P3.23) ────────────────────────────

@router.get("/javis/push/key")
async def javis_push_key(current: tuple = Depends(get_api_or_jwt_user)):
    """The VAPID public key the browser subscribes with, and how many of the
    owner's browsers are subscribed."""
    owner = await _owner(current)
    if not config.javis_push_enabled:
        return {"enabled": False, "public_key": None, "devices": 0}
    key = await asyncio.to_thread(javis_push.public_key)
    return {"enabled": True, "public_key": key, "devices": await javis_db.count_push_subscriptions(owner)}


class PushSubscriptionBody(BaseModel):
    """`PushSubscription.toJSON()` as the browser gives it."""
    endpoint: str
    keys: Dict[str, str]


@router.post("/javis/push/subscribe")
async def javis_push_subscribe(body: PushSubscriptionBody, request: Request,
                               current: tuple = Depends(get_api_or_jwt_user)):
    owner = await _owner(current)
    if not config.javis_push_enabled:
        raise HTTPException(status_code=409, detail="Web Push is off on this server (JAVIS_PUSH=0)")
    p256dh, auth = body.keys.get("p256dh", ""), body.keys.get("auth", "")
    why = javis_push.check_subscription(body.endpoint, p256dh, auth)
    if why:
        raise HTTPException(status_code=400, detail=f"Push subscription refused: {why}")
    await javis_db.upsert_push_subscription(owner, body.endpoint, p256dh, auth,
                                            request.headers.get("user-agent", ""),
                                            config.javis_push_max_subscriptions)
    return {"ok": True, "devices": await javis_db.count_push_subscriptions(owner)}


class PushUnsubscribeBody(BaseModel):
    endpoint: str


@router.post("/javis/push/unsubscribe")
async def javis_push_unsubscribe(body: PushUnsubscribeBody, current: tuple = Depends(get_api_or_jwt_user)):
    owner = await _owner(current)
    return {"removed": await javis_db.delete_push_subscription(owner, body.endpoint)}


# ── tasks (dra-task, javis_tasks.py) ─────────────────────────────────────

@router.get("/javis/tasks")
async def javis_tasks_list(view: str = "strip", status: Optional[str] = None,
                           offset: int = 0, limit: int = 30, q: str = "",
                           current: tuple = Depends(get_api_or_jwt_user)):
    """`view=strip` (default): the main line's 任务 strip — live tasks, then
    recently ended or unopened ones. `view=all`: the 后台 page — every task,
    newest first, paged, optionally one status group (live / done / failed /
    cancelled) and those containing `q`, with per-group counts. A live `javis` event (tasks=True) says
    when to re-read."""
    from javis import javis_tasks
    owner = await _owner(current)
    if view == "all":
        return await javis_tasks.page(owner, status, max(0, offset), max(1, min(limit, 100)), q)
    return {"tasks": await javis_tasks.strip(owner)}


@router.post("/javis/tasks/{task_id}/cancel")
async def javis_task_cancel(task_id: str, current: tuple = Depends(get_api_or_jwt_user)):
    """The owner stops a running task / drops a queued one; the main line hears."""
    from javis import javis_tasks
    owner = await _owner(current)
    ok, why = await javis_tasks.cancel_by_owner(owner, task_id)
    if not ok:
        raise HTTPException(status_code=404 if why == "not found" else 409, detail=why)
    return {"ok": True, "state": why}


class SeenTasks(BaseModel):
    ids: Optional[List[str]] = None   # None: every ended task


@router.post("/javis/tasks/seen")
async def javis_tasks_seen(body: SeenTasks, current: tuple = Depends(get_api_or_jwt_user)):
    """The owner opened these ended tasks: their unread dot goes."""
    owner = await _owner(current)
    await javis_db.mark_tasks_seen(owner, body.ids)
    user_events.publish(owner, "javis", tasks=True)
    return {"ok": True}



# ── watches and follow-ups (the Javis 后台 page) ─────────────────────────

@router.get("/javis/watches")
async def javis_watches(current: tuple = Depends(get_api_or_jwt_user)):
    """Every watch Javis set (active, paused, done), oldest first."""
    from javis import javis_watch
    owner = await _owner(current)
    return {"watches": [javis_watch.view(w) for w in await javis_db.list_watches(owner, active_only=False)]}


async def _watch_action(watch_id: str, action: str, current: tuple):
    from javis import javis_watch
    owner = await _owner(current)
    ok, why = await javis_watch.owner_action(owner, watch_id, action)
    if not ok:
        raise HTTPException(status_code=404 if why == "not found" else 409, detail=why)
    if action == "resume":
        javis.wake_watches()
    user_events.publish(owner, "javis", watches=True)
    return {"ok": True, "state": why}


@router.post("/javis/watches/{watch_id}/pause")
async def javis_watch_pause(watch_id: str, current: tuple = Depends(get_api_or_jwt_user)):
    return await _watch_action(watch_id, "pause", current)


@router.post("/javis/watches/{watch_id}/resume")
async def javis_watch_resume(watch_id: str, current: tuple = Depends(get_api_or_jwt_user)):
    return await _watch_action(watch_id, "resume", current)


@router.delete("/javis/watches/{watch_id}")
async def javis_watch_delete(watch_id: str, current: tuple = Depends(get_api_or_jwt_user)):
    return await _watch_action(watch_id, "delete", current)


@router.get("/javis/followups")
async def javis_followups(current: tuple = Depends(get_api_or_jwt_user)):
    """Follow-ups Javis set for itself (dra-later), soonest first."""
    owner = await _owner(current)
    return {"followups": await javis.followups_view(owner)}


@router.delete("/javis/followups/{task_id}")
async def javis_followup_delete(task_id: str, current: tuple = Depends(get_api_or_jwt_user)):
    owner = await _owner(current)
    if not await javis.cancel_followup(owner, task_id):
        raise HTTPException(status_code=404, detail="Not found")
    user_events.publish(owner, "javis", followups=True)
    return {"ok": True}
