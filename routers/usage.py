"""
Token usage: the caller's own (/usage) and every account's (/admin/usage),
both read from the append-only usage_events ledger.
"""

from datetime import datetime, time, timedelta, timezone
from typing import Dict, Optional, Tuple
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Query

from core.auth import get_api_or_jwt_user
from core.config import _valid_timezone, config
from core.db import (
    usage_by_source,
    usage_by_user,
    usage_events_since,
    usage_summary,
    usage_top_conversations,
    usage_top_javis_tasks,
    usage_top_tasks,
)
from routers.common import _admin_predicate, _owner_id_of, require_admin

router = APIRouter()


def _zone(tz: Optional[str]) -> ZoneInfo:
    return ZoneInfo(_valid_timezone(tz) or config.scheduled_default_timezone)


def _utc_start_of(day, zone: ZoneInfo) -> str:
    """The stored (UTC ISO) timestamp at which a local calendar day begins."""
    return datetime.combine(day, time.min, zone).astimezone(timezone.utc).isoformat()


def _period_starts(zone: ZoneInfo) -> Tuple[str, str]:
    today = datetime.now(zone).date()
    return _utc_start_of(today, zone), _utc_start_of(today.replace(day=1), zone)


@router.get("/usage")
async def my_usage(
    days: int = Query(30, ge=1, le=365),
    tz: Optional[str] = None,
    current: tuple = Depends(get_api_or_jwt_user),
):
    """Totals, a per-day series for the last `days` local days (empty days
    included), the range's cache-hit rate, its biggest spenders, and the
    spend per origin (typed / event / javis_task / scheduled)."""
    owner = _owner_id_of(current)
    zone = _zone(tz)
    today = datetime.now(zone).date()
    since = _utc_start_of(today - timedelta(days=days - 1), zone)

    by_day: Dict[str, Dict[str, int]] = {
        (today - timedelta(days=i)).isoformat(): {
            "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cached_tokens": 0,
        }
        for i in range(days - 1, -1, -1)
    }
    for event in await usage_events_since(owner, since):
        day = datetime.fromisoformat(event["created_at"]).astimezone(zone).date().isoformat()
        bucket = by_day.get(day)
        if bucket is not None:
            for key in bucket:
                bucket[key] += event[key]

    prompt = sum(b["prompt_tokens"] for b in by_day.values())
    cached = sum(b["cached_tokens"] for b in by_day.values())
    today_start, month_start = _period_starts(zone)
    return {
        "summary": await usage_summary(owner, today_start, month_start),
        "daily": [{"date": day, **bucket} for day, bucket in by_day.items()],
        "range_total": sum(b["total_tokens"] for b in by_day.values()),
        # Cached ⊆ prompt, so this stays within 0–1. None: nothing to rate.
        "cache_hit_rate": cached / prompt if prompt else None,
        "top_conversations": await usage_top_conversations(owner, since),
        "top_tasks": await usage_top_tasks(owner, since),
        # What work nobody watches costs (javis.md §P3.29): per origin, and
        # the dra-task tasks that cost the most. Seconds: billed only (e2b).
        "by_source": await usage_by_source(owner, since, today_start),
        "top_javis_tasks": await usage_top_javis_tasks(owner, since),
    }


@router.get("/admin/usage")
async def admin_usage(tz: Optional[str] = None, _admin: tuple = Depends(require_admin)):
    """Per-account totals. Numbers only: no titles, no conversations."""
    today_start, month_start = _period_starts(_zone(tz))
    is_admin = await _admin_predicate()
    users = await usage_by_user(today_start, month_start)
    return {"users": [{**u, "is_admin": u["id"] is not None and is_admin(u)} for u in users]}
