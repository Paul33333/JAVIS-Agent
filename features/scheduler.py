"""
Scheduled tasks (定时任务) — when a saved research prompt fires, and the
loop that fires it.

Two halves:

* Pure schedule math (`normalize_schedule`, `compute_next_run`,
  `upcoming_runs`). A schedule is a small JSON spec interpreted as WALL-CLOCK
  time in the task's IANA timezone — "every day 08:00 Asia/Shanghai" stays
  08:00 local across DST changes. `next_run_at` is stored in UTC and is the
  only column the due-query reads.

* `TaskScheduler`, an asyncio loop started in the FastAPI lifespan (single
  uvicorn worker — the documented deployment, same scope as run_registry).
  A fire does NOT run the agent itself: it calls an injected `launcher`
  (`routers.tasks._launch_scheduled_turn`) that starts an ordinary detached run
  via run_registry. A scheduled turn is therefore a normal turn in every
  respect — sidebar spinner, live re-attach, stop button, persistence,
  snapshots — and this module only books the outcome when the run ends.

Ordering rules that matter:
- `next_run_at` is advanced BEFORE the launch. A crash or exception in the
  launch then costs one fire, never a fire loop.
- Overdue fires (backend down, laptop asleep) coalesce into ONE catch-up run
  if within `scheduled_misfire_grace_seconds`, else they are recorded as
  `missed` — a 3-day outage must not unleash 3 days of research turns.
- A task is never run twice at once: a fire that finds its previous run
  still going is recorded as `skipped`.
- Scheduled fires share `scheduled_max_concurrent_runs` slots; a fire with
  no free slot stays due and starts when a slot frees (still subject to the
  grace window). A manual 立即运行 bypasses the cap — it is an explicit ask.

Accepted limit: process-local. A backend restart loses in-flight scheduled
runs (their records are failed at boot by `db.fail_interrupted_task_runs`).
"""

import asyncio
import calendar
import json
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from core import db, user_events
from core.async_utils import wait_event
from core.config import config, logger

SCHEDULE_TYPES = ("once", "daily", "weekly", "monthly", "interval")
# "javis": the fire becomes an event in the owner's Javis main line (javis.py)
# instead of a turn of its own.
CONVERSATION_MODES = ("new", "continue", "javis")
# A fire this late (seconds) is labelled 补跑 (catch-up) rather than 定时.
CATCHUP_THRESHOLD = 120
ANSWER_PREVIEW_CHARS = 280

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


class ScheduleError(ValueError):
    """Invalid schedule / task input. The message is user-facing (Chinese)."""


class RunSkipped(Exception):
    """The launcher declined to start a run (e.g. the conversation is busy).
    Recorded as `skipped`; a manual run maps it to 409."""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def to_iso(dt: Optional[datetime]) -> Optional[str]:
    """UTC ISO-8601 with a fixed `+00:00` suffix, so stored values compare
    correctly as text in the due-query."""
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ── Schedule spec ──────────────────────────────────────────────────────────


def resolve_timezone(name: Optional[str]) -> str:
    name = (name or "").strip() or config.scheduled_default_timezone
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ScheduleError(f"无法识别的时区：{name}")
    return name


def _hhmm(raw: Any) -> str:
    s = str(raw or "").strip()
    if len(s) == 4 and s[1] == ":":
        s = "0" + s  # "8:30" → "08:30"
    if not _TIME_RE.match(s):
        raise ScheduleError("时间格式应为 HH:MM（24 小时制）")
    return s


def _int(raw: Any, what: str) -> int:
    if isinstance(raw, bool):
        raise ScheduleError(f"{what}必须是整数")
    try:
        v = int(raw)
    except (TypeError, ValueError):
        raise ScheduleError(f"{what}必须是整数")
    if isinstance(raw, float) and raw != v:
        raise ScheduleError(f"{what}必须是整数")
    return v


def normalize_schedule(raw: Any, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Validate a client schedule spec and return its canonical form.

    once     {run_at: "YYYY-MM-DDTHH:MM"}   wall time in the task timezone
    daily    {time: "HH:MM"}
    weekly   {days: [0..6] (Mon=0), time}
    monthly  {day: 1..31, time}             short months clamp to their last day
    interval {hours: N, anchor?: ISO UTC}   anchor defaults to now; fires at
                                            anchor + k·N (stable across restarts)
    """
    if not isinstance(raw, dict):
        raise ScheduleError("缺少运行计划")
    kind = raw.get("type")
    if kind not in SCHEDULE_TYPES:
        raise ScheduleError("不支持的重复方式")
    if kind == "once":
        s = str(raw.get("run_at") or "").strip()[:16]
        try:
            datetime.strptime(s, "%Y-%m-%dT%H:%M")
        except ValueError:
            raise ScheduleError("请选择运行的日期和时间")
        return {"type": "once", "run_at": s}
    if kind == "daily":
        return {"type": "daily", "time": _hhmm(raw.get("time"))}
    if kind == "weekly":
        days = raw.get("days")
        if not isinstance(days, list) or not days:
            raise ScheduleError("请至少选择一天")
        out = sorted({_int(d, "星期") for d in days})
        if any(d < 0 or d > 6 for d in out):
            raise ScheduleError("星期取值应为 0（周一）到 6（周日）")
        return {"type": "weekly", "days": out, "time": _hhmm(raw.get("time"))}
    if kind == "monthly":
        day = _int(raw.get("day"), "日期")
        if not 1 <= day <= 31:
            raise ScheduleError("每月日期应在 1 到 31 之间")
        return {"type": "monthly", "day": day, "time": _hhmm(raw.get("time"))}
    # interval
    hours = _int(raw.get("hours"), "间隔小时数")
    lo, hi = config.scheduled_min_interval_hours, config.scheduled_max_interval_hours
    if not lo <= hours <= hi:
        raise ScheduleError(f"间隔应在 {lo} 到 {hi} 小时之间")
    anchor = parse_iso(raw.get("anchor")) if isinstance(raw.get("anchor"), str) else None
    return {"type": "interval", "hours": hours, "anchor": to_iso(anchor or now or utcnow())}


def _local_to_utc(d: date, hhmm: str, tz: ZoneInfo) -> datetime:
    h, m = (int(x) for x in hhmm.split(":"))
    return datetime(d.year, d.month, d.day, h, m, tzinfo=tz).astimezone(timezone.utc)


def compute_next_run(schedule: Dict[str, Any], tz_name: str, after: datetime) -> Optional[datetime]:
    """The first fire time strictly after `after` (UTC), or None when the
    schedule has no future fire (a `once` task whose time has passed)."""
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ScheduleError(f"无法识别的时区：{tz_name}")
    after = after.astimezone(timezone.utc)
    kind = schedule.get("type")
    start = after.astimezone(tz).date()

    if kind == "once":
        try:
            local = datetime.strptime(schedule["run_at"], "%Y-%m-%dT%H:%M")
        except (KeyError, TypeError, ValueError):
            raise ScheduleError("单次任务缺少运行时间")
        cand = local.replace(tzinfo=tz).astimezone(timezone.utc)
        return cand if cand > after else None

    if kind == "daily":
        for i in range(3):
            cand = _local_to_utc(start + timedelta(days=i), schedule["time"], tz)
            if cand > after:
                return cand
        return None

    if kind == "weekly":
        days = set(schedule.get("days") or [])
        if not days:
            raise ScheduleError("每周任务缺少星期")
        for i in range(9):
            d = start + timedelta(days=i)
            if d.weekday() in days:
                cand = _local_to_utc(d, schedule["time"], tz)
                if cand > after:
                    return cand
        return None

    if kind == "monthly":
        y, m = start.year, start.month
        for _ in range(14):
            last = calendar.monthrange(y, m)[1]
            cand = _local_to_utc(date(y, m, min(schedule["day"], last)), schedule["time"], tz)
            if cand > after:
                return cand
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        return None

    if kind == "interval":
        step = timedelta(hours=int(schedule["hours"]))
        anchor = parse_iso(schedule.get("anchor")) or after
        if after < anchor:
            return anchor + step
        k = int((after - anchor) / step) + 1
        cand = anchor + k * step
        while cand <= after:  # float rounding guard
            cand += step
        return cand

    raise ScheduleError("不支持的重复方式")


def upcoming_runs(schedule: Dict[str, Any], tz_name: str, after: datetime, count: int = 3) -> List[datetime]:
    out: List[datetime] = []
    cursor = after
    for _ in range(max(0, count)):
        nxt = compute_next_run(schedule, tz_name, cursor)
        if nxt is None:
            break
        out.append(nxt)
        cursor = nxt
    return out


_WEEKDAYS = "一二三四五六日"


def describe_schedule(spec: Dict[str, Any]) -> str:
    """A schedule in words — the same wording as the frontend's
    describeSchedule (utils/schedule.ts), so the agent and the UI agree."""
    kind = spec.get("type")
    if kind == "once":
        d, _, t = str(spec.get("run_at", "")).partition("T")
        try:
            _, m, day = (int(x) for x in d.split("-"))
            return f"仅一次 · {m}月{day}日 {t}"
        except ValueError:
            return "仅一次"
    if kind == "daily":
        return f"每天 {spec.get('time')}"
    if kind == "weekly":
        days = sorted(d for d in spec.get("days") or [] if isinstance(d, int) and 0 <= d <= 6)
        if len(days) == 7:
            return f"每天 {spec.get('time')}"
        if days == [0, 1, 2, 3, 4]:
            return f"工作日 {spec.get('time')}"
        if days == [5, 6]:
            return f"周末 {spec.get('time')}"
        return f"每周{'、'.join(_WEEKDAYS[d] for d in days)} {spec.get('time')}"
    if kind == "monthly":
        return f"每月 {spec.get('day')} 日 {spec.get('time')}"
    if kind == "interval":
        h = spec.get("hours") or 0
        return f"每 {h // 24} 天" if h >= 24 and h % 24 == 0 else f"每 {h} 小时"
    return "未知计划"


_STATUS_WORDS = {"succeeded": "成功", "failed": "失败", "cancelled": "已停止",
                 "skipped": "已跳过", "missed": "已错过", "running": "运行中"}


_MODE_WORDS = {"new": "每次新建对话", "continue": "延续同一对话", "javis": "送入 Javis 主线"}


def tasks_for_agent(tasks: List[Dict[str, Any]], limit: int, prompt_chars: int = 200) -> str:
    """`dra-schedule list`: the user's tasks as the agent sees them — enough
    to spot a duplicate or answer "我有哪些定时任务", not the full prompts.
    The caller redacts the result."""
    # Javis: the follow-ups the agent set for itself (`dra-later`) are rows
    # here too, but not the user's tasks — `dra-later list` shows them.
    followups = sum(1 for t in tasks if t.get("created_by") == "agent")
    tasks = [t for t in tasks if t.get("created_by") != "agent"]
    tail = (f"\n（另有 {followups} 条是你用 dra-later 给自己设的一次性跟进，不是用户的任务；"
            "用 dra-later list 查看。）" if followups else "")
    if not tasks:
        return f"[dra-schedule] 用户目前没有定时任务（上限 {limit} 个）。" + tail
    lines = [f"[dra-schedule] 用户现有 {len(tasks)} 个定时任务（上限 {limit} 个）。"
             "Agent 不能修改或删除它们；要改，请用户在「定时任务」页面编辑。"]
    for i, t in enumerate(tasks, 1):
        tz_name = t.get("timezone") or config.scheduled_default_timezone
        try:
            tz = ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, ValueError):
            tz = timezone.utc
        nxt = parse_iso(t.get("next_run_at"))
        state = "已启用" if t.get("enabled") else "已暂停"
        if not t.get("enabled") and t.get("disabled_reason"):
            state += f"（{t['disabled_reason']}）"
        bits = [describe_schedule(t.get("schedule") or {}) + f" ({tz_name})",
                _MODE_WORDS.get(t.get("conversation_mode"), "每次新建对话"),
                state]
        if nxt:
            bits.append(f"下次 {nxt.astimezone(tz):%Y-%m-%d %H:%M}")
        if t.get("last_status"):
            bits.append(f"上次{_STATUS_WORDS.get(t['last_status'], t['last_status'])}")
        prompt = " ".join(str(t.get("prompt") or "").split())
        if len(prompt) > prompt_chars:
            prompt = prompt[:prompt_chars] + "…"
        lines.append(f"{i}. 「{t.get('name')}」 — " + " · ".join(bits) + f"\n   内容：{prompt}")
    return "\n".join(lines) + tail


def normalize_task_input(body: Dict[str, Any], partial: bool = False) -> Dict[str, Any]:
    """Validate name / prompt / mode (the schedule has its own normalizer).
    `partial` skips required-field checks for PATCH."""
    out: Dict[str, Any] = {}
    if "name" in body or not partial:
        name = " ".join(str(body.get("name") or "").split())
        if not name:
            raise ScheduleError("请填写任务名称")
        out["name"] = name[:config.scheduled_name_max_chars]
    if "prompt" in body or not partial:
        prompt = str(body.get("prompt") or "").strip()
        if not prompt:
            raise ScheduleError("请填写任务内容")
        if len(prompt) > config.scheduled_prompt_max_chars:
            raise ScheduleError(f"任务内容过长（最多 {config.scheduled_prompt_max_chars} 字）")
        out["prompt"] = prompt
    if "conversation_mode" in body or not partial:
        mode = body.get("conversation_mode") or "new"
        if mode not in CONVERSATION_MODES:
            raise ScheduleError("不支持的结果保存方式")
        out["conversation_mode"] = mode
    return out


# ── Run outcome ────────────────────────────────────────────────────────────


def _event_payload(ev: str) -> Optional[Dict[str, Any]]:
    try:
        payload = json.loads(ev[6:].strip())
    except (json.JSONDecodeError, TypeError):
        return None
    return payload if isinstance(payload, dict) else None


def run_outcome(run) -> Dict[str, Any]:
    """Read a finished run_registry.Run's buffered SSE events into a run
    record: status, error, answer preview, token usage, processing time."""
    complete: Optional[Dict[str, Any]] = None
    last_error: Optional[str] = None
    for ev in run.events:
        if not ev.startswith("data: {"):
            continue
        # Cheap substring checks first: the buffer holds thousands of
        # per-character tool_call_delta events.
        if '"type": "complete"' in ev:
            complete = _event_payload(ev) or complete
        elif '"type": "error"' in ev:
            p = _event_payload(ev)
            if p and p.get("message"):
                last_error = str(p["message"]).strip()
    task = getattr(run, "task", None)
    cancelled = task is not None and task.done() and task.cancelled()

    out: Dict[str, Any] = {"status": "failed", "error": None, "answer_preview": None,
                           "token_usage": None, "processing_time": None, "memory_writes": 0}
    if complete:
        mw = complete.get("memory_writes")
        if isinstance(mw, int) and not isinstance(mw, bool) and mw > 0:
            out["memory_writes"] = mw
        tu = complete.get("token_usage")
        if isinstance(tu, dict) and isinstance(tu.get("total_tokens"), (int, float)) and tu["total_tokens"] > 0:
            out["token_usage"] = json.dumps(tu)
        pt = complete.get("processing_time")
        if isinstance(pt, (int, float)) and not isinstance(pt, bool):
            out["processing_time"] = float(pt)
        answer = " ".join(str(complete.get("answer") or "").split())
        if answer:
            out["answer_preview"] = answer[:ANSWER_PREVIEW_CHARS]
    if cancelled:
        out.update(status="cancelled", error="已手动停止")
    elif complete and complete.get("ok", True) is not False:
        out["status"] = "succeeded"
    else:
        err = (complete or {}).get("error") or last_error or "运行失败"
        out["error"] = str(err).replace("⚠️", "").strip()[:500] or "运行失败"
    return out


# ── The loop ───────────────────────────────────────────────────────────────

# (task, trigger) -> (conversation_id, run_registry.Run)
Launcher = Callable[[Dict[str, Any], str], Awaitable[Tuple[str, Any]]]


class TaskScheduler:
    def __init__(self, launcher: Launcher, *, tick_seconds: Optional[int] = None,
                 max_concurrent: Optional[int] = None):
        self._launcher = launcher
        self._tick_seconds = tick_seconds or config.scheduler_tick_seconds
        self._max_concurrent = max_concurrent or config.scheduled_max_concurrent_runs
        # task_id -> {"run_id", "trigger", "conversation_id", "watcher"}.
        # Reserved synchronously before the first await of a launch, so a
        # tick and a manual 立即运行 can never both start the same task.
        self._active: Dict[str, Dict[str, Any]] = {}
        self._wake = asyncio.Event()
        self._loop_task: Optional[asyncio.Task] = None

    # ── lifecycle ──

    def start(self) -> None:
        if self._loop_task is None:
            self._loop_task = asyncio.get_running_loop().create_task(self._main())

    async def stop(self) -> None:
        tasks = [t for t in [self._loop_task] + [a.get("watcher") for a in self._active.values()] if t]
        for t in tasks:
            t.cancel()
        for t in tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        self._loop_task = None

    def wake(self) -> None:
        """Re-plan now (a task was created / edited / a slot freed)."""
        self._wake.set()

    # ── queries ──

    def active_run(self, task_id: str) -> Optional[Dict[str, Any]]:
        a = self._active.get(task_id)
        return {k: a.get(k) for k in ("run_id", "trigger", "conversation_id")} if a else None

    def is_running(self, task_id: str) -> bool:
        return task_id in self._active

    def _scheduled_in_flight(self) -> int:
        return sum(1 for a in self._active.values() if a.get("trigger") != "manual")

    # ── loop ──

    async def _main(self) -> None:
        while True:
            self._wake.clear()  # before the tick: a wake during it is not lost
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Scheduler tick failed: {e}")
            # wait_event, not asyncio.wait_for: 3.10's wait_for swallows a
            # cancellation that lands as the event fires (async_utils), which
            # left stop() awaiting this loop forever in CI.
            await wait_event(self._wake, await self._sleep_seconds())

    async def _sleep_seconds(self) -> float:
        # The earliest FUTURE fire: an overdue task is waiting for a free
        # slot (a finishing run wakes us), and keying the sleep on it made
        # every other upcoming fire wait out a full tick.
        nxt = parse_iso(await db.earliest_next_run_at(after=to_iso(utcnow())))
        if nxt is None:
            return self._tick_seconds
        delta = (nxt - utcnow()).total_seconds()
        return max(1.0, min(delta + 0.5, self._tick_seconds))

    async def tick(self, now: Optional[datetime] = None) -> None:
        now = now or utcnow()
        for task in await db.due_scheduled_tasks(to_iso(now)):
            try:
                await self._handle_due(task, now)
            except Exception as e:
                logger.error(f"Scheduled task {task.get('id')} fire failed: {e}")

    async def _handle_due(self, task: Dict[str, Any], now: datetime) -> None:
        tid = task["id"]
        scheduled_for = parse_iso(task["next_run_at"]) or now
        late = (now - scheduled_for).total_seconds()
        try:
            nxt = compute_next_run(task["schedule"], task["timezone"], now)
        except (ScheduleError, KeyError, TypeError, ValueError) as e:
            await db.update_scheduled_task(tid, touch=False, enabled=False, next_run_at=None,
                                           disabled_reason=f"运行计划无效：{e}")
            return
        # Every missed occurrence collapses into this one decision.
        advance: Dict[str, Any] = {"next_run_at": to_iso(nxt)}
        if nxt is None:
            advance["enabled"] = False  # a `once` task is done after its fire

        if late > config.scheduled_misfire_grace_seconds:
            await db.update_scheduled_task(tid, touch=False, **advance)
            await db.create_task_run(
                tid, task["user_id"], "schedule", status="missed",
                scheduled_for=to_iso(scheduled_for),
                error="错过了计划时间（服务未运行或设备休眠），本次已跳过")
            return
        if self.is_running(tid):
            await db.update_scheduled_task(tid, touch=False, **advance)
            await db.create_task_run(
                tid, task["user_id"], "schedule", status="skipped",
                scheduled_for=to_iso(scheduled_for), error="上一次运行尚未结束，本次已跳过")
            return
        if self._scheduled_in_flight() >= self._max_concurrent:
            return  # stays due; a finishing run wakes the loop
        trigger = "catchup" if late > CATCHUP_THRESHOLD else "schedule"
        # Reserve BEFORE the first await: the advance below yields to the
        # event loop, and a 立即运行 landing in that gap passed the
        # is_running check and started the same task a second time.
        slot = self._reserve(tid, trigger)
        try:
            await db.update_scheduled_task(tid, touch=False, **advance)
        except Exception:
            self._release(tid, slot)
            raise
        await self._launch(task, trigger, to_iso(scheduled_for), slot)

    async def run_now(self, task: Dict[str, Any]) -> Dict[str, Any]:
        """Manual 立即运行. Raises RunSkipped when the task is already running
        or the launcher declines."""
        if self.is_running(task["id"]):
            raise RunSkipped("该任务正在运行中")
        result = await self._launch(task, "manual", None, self._reserve(task["id"], "manual"))
        if result.get("skipped"):
            raise RunSkipped(result["error"])
        if result.get("error"):
            raise RuntimeError(result["error"])
        return result

    def _reserve(self, tid: str, trigger: str) -> Dict[str, Any]:
        """Claim the task's single run slot. Synchronous on purpose — callers
        check is_running and reserve with no await in between."""
        slot: Dict[str, Any] = {"run_id": None, "trigger": trigger,
                                "conversation_id": None, "watcher": None}
        self._active[tid] = slot
        return slot

    async def _launch(self, task: Dict[str, Any], trigger: str,
                      scheduled_for: Optional[str], slot: Dict[str, Any]) -> Dict[str, Any]:
        tid = task["id"]
        run_id = None
        try:
            run_id = await db.create_task_run(tid, task["user_id"], trigger,
                                              scheduled_for=scheduled_for)
            slot["run_id"] = run_id
            conv_id, run = await self._launcher(task, trigger)
        except RunSkipped as e:
            self._release(tid, slot)
            if run_id is not None:
                await db.finish_task_run(run_id, "skipped", error=str(e))
            return {"run_id": run_id, "skipped": True, "error": str(e)}
        except Exception as e:
            logger.error(f"Scheduled task {tid} launch failed: {e}")
            self._release(tid, slot)
            msg = f"启动失败：{e}"[:500]
            if run_id is not None:
                await db.finish_task_run(run_id, "failed", error=msg, unread=True)
            await db.record_task_outcome(tid, "failed", config.scheduled_max_consecutive_failures)
            user_events.publish(task.get("user_id"), "inbox")
            return {"run_id": run_id, "error": msg}
        if run is None:
            # Delivered as an event into the Javis main line: the turn that
            # handles it belongs to the main line, not to this task.
            self._release(tid, slot)
            await db.finish_task_run(run_id, "succeeded", answer_preview="已送入 Javis 主线")
            await db.record_task_outcome(tid, "succeeded", config.scheduled_max_consecutive_failures)
            try:
                await db.set_task_run_conversation(run_id, conv_id)
            except Exception:
                pass
            logger.info(f"Scheduled task {tid} fired ({trigger}) → Javis main line event")
            return {"run_id": run_id, "conversation_id": conv_id}
        slot["conversation_id"] = conv_id
        slot["owner"] = task.get("user_id")
        # Watcher first: it is what releases the slot. A failing DB write
        # below must not leave the task "running" until the next restart.
        slot["watcher"] = asyncio.get_running_loop().create_task(
            self._watch(tid, run_id, run, slot))
        try:
            await db.set_task_run_conversation(run_id, conv_id)
        except Exception as e:
            logger.error(f"Scheduled task {tid}: failed to link run {run_id} to {conv_id}: {e}")
        user_events.publish(task.get("user_id"), "inbox")
        logger.info(f"Scheduled task {tid} fired ({trigger}) → conversation {conv_id}")
        return {"run_id": run_id, "conversation_id": conv_id}

    def _release(self, tid: str, slot: Dict[str, Any]) -> None:
        if self._active.get(tid) is slot:
            self._active.pop(tid, None)
        self.wake()

    async def _watch(self, tid: str, run_id: int, run, slot: Dict[str, Any]) -> None:
        try:
            if getattr(run, "task", None) is not None:
                await asyncio.wait([run.task])  # never raises, even if cancelled
            outcome = run_outcome(run)
            status = outcome.pop("status")
            await db.finish_task_run(run_id, status, unread=status in ("succeeded", "failed"),
                                     **outcome)
            await db.record_task_outcome(tid, status, config.scheduled_max_consecutive_failures)
            await db.prune_task_runs(tid, config.scheduled_runs_keep_per_task)
            user_events.publish(slot.get("owner"), "inbox")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Scheduled task {tid} bookkeeping failed: {e}")
        finally:
            self._release(tid, slot)


_scheduler: Optional[TaskScheduler] = None


def get_scheduler() -> Optional[TaskScheduler]:
    return _scheduler


def set_scheduler(s: Optional[TaskScheduler]) -> None:
    global _scheduler
    _scheduler = s
