"""Scheduled tasks (定时任务): schedule math, DB bookkeeping, the firing loop,
the launcher that turns a task into a detached run, and the endpoints."""

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from fastapi import HTTPException

from agent.prompts import get_system_prompt
from core import db as db_mod, run_registry
from core.config import config
from features import scheduler as sched

UTC = timezone.utc


def _utc(*a):
    return datetime(*a, tzinfo=UTC)


@pytest_asyncio.fixture
async def tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "conversations.db"))
    await db_mod.init_db()


@pytest.fixture(autouse=True)
def _clean_registry():
    run_registry._runs.clear()
    yield
    run_registry._runs.clear()


async def _user(name="alice"):
    return await db_mod.create_user(name, "x")


async def _task(user_id, schedule=None, next_run_at=None, enabled=True, mode="new", tz="Asia/Shanghai"):
    schedule = schedule or {"type": "daily", "time": "08:00"}
    return await db_mod.create_scheduled_task(
        user_id, "每日简报", "总结今天的 AI 新闻", schedule, tz, mode, enabled, next_run_at)


# ── Schedule math ──────────────────────────────────────────────────────────


class TestNormalizeSchedule:
    def test_daily_pads_hour(self):
        assert sched.normalize_schedule({"type": "daily", "time": "8:05"}) == {"type": "daily", "time": "08:05"}

    @pytest.mark.parametrize("bad", [
        {"type": "daily", "time": "24:00"},
        {"type": "daily", "time": "abc"},
        {"type": "weekly", "days": [], "time": "08:00"},
        {"type": "weekly", "days": [7], "time": "08:00"},
        {"type": "weekly", "days": [True], "time": "08:00"},
        {"type": "monthly", "day": 0, "time": "08:00"},
        {"type": "monthly", "day": 32, "time": "08:00"},
        {"type": "interval", "hours": 0},
        {"type": "interval", "hours": 1.5},
        {"type": "once", "run_at": "tomorrow"},
        {"type": "cron", "expr": "* * * * *"},
        "daily",
    ])
    def test_rejects(self, bad):
        with pytest.raises(sched.ScheduleError):
            sched.normalize_schedule(bad)

    def test_weekly_dedupes_and_sorts(self):
        s = sched.normalize_schedule({"type": "weekly", "days": [4, 0, 4], "time": "09:30"})
        assert s["days"] == [0, 4]

    def test_interval_gets_anchor_and_keeps_given_one(self):
        now = _utc(2026, 10, 21, 3, 0)
        s = sched.normalize_schedule({"type": "interval", "hours": 6}, now=now)
        assert s["anchor"] == "2026-10-21T03:00:00+00:00"
        again = sched.normalize_schedule(s, now=now + timedelta(days=3))
        assert again["anchor"] == s["anchor"]  # editing other fields must not shift the grid

    def test_resolve_timezone(self):
        assert sched.resolve_timezone(None) == config.scheduled_default_timezone
        assert sched.resolve_timezone("America/New_York") == "America/New_York"
        with pytest.raises(sched.ScheduleError):
            sched.resolve_timezone("Mars/Base")

    def test_task_input(self):
        out = sched.normalize_task_input({"name": "  a \n b ", "prompt": " p ", "conversation_mode": "continue"})
        assert out == {"name": "a b", "prompt": "p", "conversation_mode": "continue"}
        with pytest.raises(sched.ScheduleError):
            sched.normalize_task_input({"name": "x", "prompt": ""})
        with pytest.raises(sched.ScheduleError):
            sched.normalize_task_input({"name": "x", "prompt": "p", "conversation_mode": "fork"})
        assert sched.normalize_task_input({"prompt": "q"}, partial=True) == {"prompt": "q"}


class TestComputeNextRun:
    def test_daily_in_task_timezone(self):
        # 08:00 Shanghai = 00:00 UTC.
        after = _utc(2026, 10, 20, 23, 0)
        assert sched.compute_next_run({"type": "daily", "time": "08:00"}, "Asia/Shanghai", after) \
            == _utc(2026, 10, 21, 0, 0)
        # Strictly after: exactly at the fire time → tomorrow.
        assert sched.compute_next_run({"type": "daily", "time": "08:00"}, "Asia/Shanghai",
                                      _utc(2026, 10, 21, 0, 0)) == _utc(2026, 10, 22, 0, 0)

    def test_daily_keeps_wall_time_across_dst(self):
        s = {"type": "daily", "time": "08:00"}
        # New York: EDT (UTC-4) until 2026-11-01, then EST (UTC-5).
        before = sched.compute_next_run(s, "America/New_York", _utc(2026, 10, 30, 13, 0))
        after = sched.compute_next_run(s, "America/New_York", _utc(2026, 10, 31, 13, 0))
        assert before == _utc(2026, 10, 31, 12, 0)  # 08:00 EDT
        assert after == _utc(2026, 11, 1, 13, 0)    # 08:00 EST

    def test_weekly(self):
        # 2026-10-21 is a Wednesday (weekday 2).
        s = {"type": "weekly", "days": [0, 4], "time": "09:00"}
        nxt = sched.compute_next_run(s, "UTC", _utc(2026, 10, 21, 12, 0))
        assert nxt == _utc(2026, 10, 23, 9, 0)  # Friday
        nxt = sched.compute_next_run(s, "UTC", _utc(2026, 10, 23, 9, 0))
        assert nxt == _utc(2026, 10, 26, 9, 0)  # next Monday

    def test_monthly_clamps_to_month_end(self):
        s = {"type": "monthly", "day": 31, "time": "10:00"}
        assert sched.compute_next_run(s, "UTC", _utc(2027, 2, 1)) == _utc(2027, 2, 28, 10, 0)
        assert sched.compute_next_run(s, "UTC", _utc(2028, 2, 1)) == _utc(2028, 2, 29, 10, 0)
        assert sched.compute_next_run(s, "UTC", _utc(2026, 12, 31, 11, 0)) == _utc(2027, 1, 31, 10, 0)

    def test_once(self):
        s = {"type": "once", "run_at": "2026-10-22T08:00"}
        assert sched.compute_next_run(s, "Asia/Shanghai", _utc(2026, 10, 21)) == _utc(2026, 10, 22, 0, 0)
        assert sched.compute_next_run(s, "Asia/Shanghai", _utc(2026, 10, 22, 0, 0)) is None

    def test_interval_grid_is_anchored(self):
        s = {"type": "interval", "hours": 6, "anchor": "2026-10-21T00:00:00+00:00"}
        assert sched.compute_next_run(s, "UTC", _utc(2026, 10, 21, 0, 0)) == _utc(2026, 10, 21, 6, 0)
        assert sched.compute_next_run(s, "UTC", _utc(2026, 10, 21, 7, 59)) == _utc(2026, 10, 21, 12, 0)
        # Down for 3 days: the next fire is on the grid, not "now + 6h".
        assert sched.compute_next_run(s, "UTC", _utc(2026, 10, 24, 1, 0)) == _utc(2026, 10, 24, 6, 0)

    def test_upcoming(self):
        runs = sched.upcoming_runs({"type": "daily", "time": "08:00"}, "UTC", _utc(2026, 10, 21, 9, 0), 3)
        assert runs == [_utc(2026, 10, 22, 8), _utc(2026, 10, 23, 8), _utc(2026, 10, 24, 8)]
        once = sched.upcoming_runs({"type": "once", "run_at": "2026-10-22T08:00"}, "UTC", _utc(2026, 10, 21), 3)
        assert len(once) == 1


# ── DB ─────────────────────────────────────────────────────────────────────


class TestTaskDb:
    @pytest.mark.asyncio
    async def test_crud_and_due(self, tmp_db):
        u = await _user()
        t = await _task(u["id"], next_run_at="2026-10-21T00:00:00+00:00")
        assert t["schedule"] == {"type": "daily", "time": "08:00"} and t["enabled"] is True
        assert [x["id"] for x in await db_mod.list_scheduled_tasks(u["id"])] == [t["id"]]
        assert await db_mod.list_scheduled_tasks("someone-else") == []
        assert await db_mod.count_scheduled_tasks(u["id"]) == 1

        assert [x["id"] for x in await db_mod.due_scheduled_tasks("2026-10-21T00:00:00+00:00")] == [t["id"]]
        assert await db_mod.due_scheduled_tasks("2026-10-20T23:59:59+00:00") == []
        await db_mod.update_scheduled_task(t["id"], enabled=False)
        assert await db_mod.due_scheduled_tasks("2027-01-01T00:00:00+00:00") == []

        with pytest.raises(ValueError):
            await db_mod.update_scheduled_task(t["id"], user_id="evil")

    @pytest.mark.asyncio
    async def test_unknown_user(self, tmp_db):
        with pytest.raises(db_mod.UnknownUserError):
            await _task("ghost")

    @pytest.mark.asyncio
    async def test_delete_task_keeps_conversations_and_unlinks(self, tmp_db):
        u = await _user()
        t = await _task(u["id"])
        conv = await db_mod.create_conversation("r", u["id"], scheduled_task_id=t["id"])
        await db_mod.create_task_run(t["id"], u["id"], "manual", conversation_id=conv["id"])
        assert await db_mod.delete_scheduled_task(t["id"])
        kept = await db_mod.get_conversation(conv["id"])
        assert kept is not None and kept["scheduled_task_id"] is None
        assert await db_mod.list_task_runs(t["id"]) == []  # cascade

    @pytest.mark.asyncio
    async def test_delete_conversation_unlinks_runs_and_task(self, tmp_db):
        u = await _user()
        t = await _task(u["id"], mode="continue")
        conv = await db_mod.create_conversation("r", u["id"], scheduled_task_id=t["id"])
        await db_mod.update_scheduled_task(t["id"], touch=False, conversation_id=conv["id"])
        rid = await db_mod.create_task_run(t["id"], u["id"], "manual", conversation_id=conv["id"])
        await db_mod.delete_conversation(conv["id"])
        assert (await db_mod.get_task_run(rid))["conversation_id"] is None
        assert (await db_mod.get_scheduled_task(t["id"]))["conversation_id"] is None

    @pytest.mark.asyncio
    async def test_outcome_streak_and_auto_pause(self, tmp_db):
        u = await _user()
        t = await _task(u["id"], next_run_at="2026-10-21T00:00:00+00:00")
        for _ in range(2):
            await db_mod.record_task_outcome(t["id"], "failed", 3)
        await db_mod.record_task_outcome(t["id"], "cancelled", 3)  # neutral
        got = await db_mod.get_scheduled_task(t["id"])
        assert got["consecutive_failures"] == 2 and got["enabled"]
        got = await db_mod.record_task_outcome(t["id"], "failed", 3)
        assert not got["enabled"] and got["next_run_at"] is None and "自动暂停" in got["disabled_reason"]
        assert got["last_status"] == "failed" and got["last_run_at"]

        t2 = await _task(u["id"])
        await db_mod.record_task_outcome(t2["id"], "failed", 3)
        got = await db_mod.record_task_outcome(t2["id"], "succeeded", 3)
        assert got["consecutive_failures"] == 0

    @pytest.mark.asyncio
    async def test_inbox_scoping_and_mark_read(self, tmp_db):
        a, b = await _user("a"), await _user("b")
        ta, tb = await _task(a["id"]), await _task(b["id"])
        r1 = await db_mod.create_task_run(ta["id"], a["id"], "schedule")
        await db_mod.finish_task_run(r1, "succeeded", answer_preview="hi", unread=True)
        r2 = await db_mod.create_task_run(ta["id"], a["id"], "schedule", conversation_id="c2")
        await db_mod.finish_task_run(r2, "failed", error="x", unread=True)
        await db_mod.create_task_run(ta["id"], a["id"], "manual")  # running
        rb = await db_mod.create_task_run(tb["id"], b["id"], "schedule")
        await db_mod.finish_task_run(rb, "succeeded", unread=True)

        inbox = await db_mod.inbox_runs(a["id"])
        assert inbox["unread_count"] == 2
        assert {r["id"] for r in inbox["unread"]} == {r1, r2}
        assert inbox["unread"][0]["task_name"] == "每日简报"
        assert len(inbox["running"]) == 1
        # The API-key caller (None) sees and clears no account's runs.
        assert (await db_mod.inbox_runs(None))["unread_count"] == 0
        assert await db_mod.mark_task_runs_read(None, all_runs=True) == 0
        assert await db_mod.list_scheduled_tasks(None) == []

        # b cannot clear a's notifications.
        assert await db_mod.mark_task_runs_read(b["id"], run_ids=[r1]) == 0
        assert await db_mod.mark_task_runs_read(a["id"], conversation_id="c2") == 1
        assert await db_mod.mark_task_runs_read(a["id"]) == 0  # no selector → no-op
        assert await db_mod.mark_task_runs_read(a["id"], all_runs=True) == 1
        assert (await db_mod.inbox_runs(a["id"]))["unread_count"] == 0

    @pytest.mark.asyncio
    async def test_interrupted_runs_fail_at_boot_and_prune(self, tmp_db):
        u = await _user()
        t = await _task(u["id"])
        rid = await db_mod.create_task_run(t["id"], u["id"], "schedule")
        assert await db_mod.fail_interrupted_task_runs() == 1
        r = await db_mod.get_task_run(rid)
        assert r["status"] == "failed" and r["read"] is False and "重启" in r["error"]

        for _ in range(5):
            await db_mod.create_task_run(t["id"], u["id"], "schedule", status="missed")
        await db_mod.prune_task_runs(t["id"], 3)
        assert len(await db_mod.list_task_runs(t["id"])) == 3

    @pytest.mark.asyncio
    async def test_message_source_roundtrip(self, tmp_db):
        conv = await db_mod.create_conversation()
        await db_mod.add_message(conv["id"], "user", "q", source="scheduled")
        await db_mod.add_message(conv["id"], "user", "typed")
        msgs = await db_mod.get_messages(conv["id"])
        assert [m["source"] for m in msgs] == ["scheduled", None]


# ── Run outcome ────────────────────────────────────────────────────────────


def _ev(payload):
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


class _FakeRun:
    def __init__(self, events, task=None):
        self.events = events
        self.task = task


class TestRunOutcome:
    def test_success(self):
        run = _FakeRun([
            _ev({"type": "text", "content": "x"}),
            _ev({"type": "complete", "answer": "# 结论\n\n今天  有三条新闻", "ok": True,
                 "processing_time": 12.5, "token_usage": {"total_tokens": 900}}),
            "data: [DONE]\n\n",
        ])
        out = sched.run_outcome(run)
        assert out["status"] == "succeeded"
        assert out["answer_preview"] == "# 结论 今天 有三条新闻"
        assert out["processing_time"] == 12.5 and json.loads(out["token_usage"])["total_tokens"] == 900

    def test_failed_turn_and_pre_complete_error(self):
        out = sched.run_outcome(_FakeRun([_ev({"type": "complete", "answer": "partial", "ok": False,
                                              "error": "model 500"})]))
        assert out["status"] == "failed" and out["error"] == "model 500"
        out = sched.run_outcome(_FakeRun([_ev({"type": "error", "message": "\n\n⚠️ Error: sandbox"})]))
        assert out["status"] == "failed" and out["error"] == "Error: sandbox"
        assert sched.run_outcome(_FakeRun([]))["error"] == "运行失败"

    @pytest.mark.asyncio
    async def test_cancelled(self):
        t = asyncio.ensure_future(asyncio.sleep(10))
        t.cancel()
        await asyncio.wait([t])
        assert sched.run_outcome(_FakeRun([], task=t))["status"] == "cancelled"


# ── The loop ───────────────────────────────────────────────────────────────


def _fake_launcher(calls, *, answer="done", ok=True, gate=None, skip=False, boom=False):
    async def launcher(task, trigger):
        calls.append((task["id"], trigger))
        if skip:
            raise sched.RunSkipped("busy")
        if boom:
            raise RuntimeError("no sandbox")
        conv = await db_mod.create_conversation("t", task["user_id"], scheduled_task_id=task["id"])

        async def agen():
            if gate is not None:
                await gate.wait()
            yield _ev({"type": "complete", "answer": answer, "ok": ok,
                       **({} if ok else {"error": "boom"})})
            yield "data: [DONE]\n\n"

        run = run_registry.start_run(conv["id"], agen(), human_available=False)
        return conv["id"], run
    return launcher


async def _drain(s: sched.TaskScheduler):
    for a in list(s._active.values()):
        if a.get("watcher"):
            await a["watcher"]


class TestTaskScheduler:
    @pytest.mark.asyncio
    async def test_due_task_fires_and_advances(self, tmp_db):
        u = await _user()
        now = _utc(2026, 10, 21, 0, 0, 30)
        t = await _task(u["id"], next_run_at="2026-10-21T00:00:00+00:00")
        calls = []
        # Gated: an ungated fake run can finish before tick() returns, and
        # is_running below then raced it (intermittent failure).
        gate = asyncio.Event()
        s = sched.TaskScheduler(_fake_launcher(calls, answer="三条新闻", gate=gate))
        await s.tick(now)
        assert calls == [(t["id"], "schedule")]
        got = await db_mod.get_scheduled_task(t["id"])
        assert got["next_run_at"] == "2026-10-22T00:00:00+00:00"  # advanced before the run ends
        assert s.is_running(t["id"])
        gate.set()
        await _drain(s)
        assert not s.is_running(t["id"])
        [run] = await db_mod.list_task_runs(t["id"])
        assert run["status"] == "succeeded" and run["answer_preview"] == "三条新闻"
        assert run["read"] is False and run["conversation_id"]
        assert run["scheduled_for"] == "2026-10-21T00:00:00+00:00"
        assert (await db_mod.get_scheduled_task(t["id"]))["last_status"] == "succeeded"

    @pytest.mark.asyncio
    async def test_once_task_disables_after_fire(self, tmp_db):
        u = await _user()
        t = await _task(u["id"], schedule={"type": "once", "run_at": "2026-10-21T08:00"},
                        next_run_at="2026-10-21T00:00:00+00:00")
        s = sched.TaskScheduler(_fake_launcher([]))
        await s.tick(_utc(2026, 10, 21, 0, 0, 5))
        got = await db_mod.get_scheduled_task(t["id"])
        assert got["enabled"] is False and got["next_run_at"] is None
        await _drain(s)

    @pytest.mark.asyncio
    async def test_late_fire_is_catchup_and_far_late_is_missed(self, tmp_db):
        u = await _user()
        t1 = await _task(u["id"], next_run_at="2026-10-21T00:00:00+00:00")
        calls = []
        s = sched.TaskScheduler(_fake_launcher(calls))
        await s.tick(_utc(2026, 10, 21, 2, 0))  # 2h late, inside the grace window
        assert calls == [(t1["id"], "catchup")]
        await _drain(s)

        t2 = await _task(u["id"], next_run_at="2026-10-18T00:00:00+00:00")
        calls.clear()
        await s.tick(_utc(2026, 10, 21, 2, 0))  # 3 days late
        assert calls == []
        [run] = await db_mod.list_task_runs(t2["id"])
        assert run["status"] == "missed" and run["read"] is True
        # All missed occurrences coalesced: the next fire is in the future.
        assert (await db_mod.get_scheduled_task(t2["id"]))["next_run_at"] == "2026-10-22T00:00:00+00:00"

    @pytest.mark.asyncio
    async def test_still_running_is_skipped(self, tmp_db):
        u = await _user()
        t = await _task(u["id"], schedule={"type": "interval", "hours": 1,
                                           "anchor": "2026-10-21T00:00:00+00:00"},
                        next_run_at="2026-10-21T01:00:00+00:00")
        gate = asyncio.Event()
        s = sched.TaskScheduler(_fake_launcher([], gate=gate))
        await s.tick(_utc(2026, 10, 21, 1, 0, 1))
        assert s.is_running(t["id"])
        await s.tick(_utc(2026, 10, 21, 2, 0, 1))
        runs = await db_mod.list_task_runs(t["id"])
        assert [r["status"] for r in runs] == ["skipped", "running"]
        gate.set()
        await _drain(s)

    @pytest.mark.asyncio
    async def test_concurrency_cap_leaves_task_due(self, tmp_db):
        u = await _user()
        t1 = await _task(u["id"], next_run_at="2026-10-21T00:00:00+00:00")
        t2 = await _task(u["id"], next_run_at="2026-10-21T00:00:00+00:00")
        gate = asyncio.Event()
        calls = []
        s = sched.TaskScheduler(_fake_launcher(calls, gate=gate), max_concurrent=1)
        await s.tick(_utc(2026, 10, 21, 0, 0, 10))
        assert len(calls) == 1
        waiting = t2["id"] if calls[0][0] == t1["id"] else t1["id"]
        assert (await db_mod.get_scheduled_task(waiting))["next_run_at"] == "2026-10-21T00:00:00+00:00"
        gate.set()
        await _drain(s)
        await s.tick(_utc(2026, 10, 21, 0, 1))
        assert len(calls) == 2
        await _drain(s)

    @pytest.mark.asyncio
    async def test_launch_failure_and_skip_are_recorded(self, tmp_db):
        u = await _user()
        t = await _task(u["id"], next_run_at="2026-10-21T00:00:00+00:00")
        s = sched.TaskScheduler(_fake_launcher([], boom=True))
        await s.tick(_utc(2026, 10, 21, 0, 0, 5))
        [run] = await db_mod.list_task_runs(t["id"])
        assert run["status"] == "failed" and "no sandbox" in run["error"] and run["read"] is False
        assert (await db_mod.get_scheduled_task(t["id"]))["consecutive_failures"] == 1
        assert not s.is_running(t["id"])

        s2 = sched.TaskScheduler(_fake_launcher([], skip=True))
        with pytest.raises(sched.RunSkipped):
            await s2.run_now(await db_mod.get_scheduled_task(t["id"]))

    @pytest.mark.asyncio
    async def test_failed_run_counts_toward_auto_pause(self, tmp_db, monkeypatch):
        monkeypatch.setattr(config, "scheduled_max_consecutive_failures", 1)
        u = await _user()
        t = await _task(u["id"])
        s = sched.TaskScheduler(_fake_launcher([], ok=False))
        await s.run_now(t)
        await _drain(s)
        got = await db_mod.get_scheduled_task(t["id"])
        assert got["enabled"] is False and got["disabled_reason"]
        [run] = await db_mod.list_task_runs(t["id"])
        assert run["status"] == "failed" and run["error"] == "boom"

    @pytest.mark.asyncio
    async def test_run_now_rejects_parallel_and_bypasses_cap(self, tmp_db):
        u = await _user()
        t = await _task(u["id"])
        gate = asyncio.Event()
        s = sched.TaskScheduler(_fake_launcher([], gate=gate), max_concurrent=1)
        res = await s.run_now(t)
        assert res["conversation_id"] and s.active_run(t["id"])["trigger"] == "manual"
        with pytest.raises(sched.RunSkipped):
            await s.run_now(t)
        assert s._scheduled_in_flight() == 0  # manual runs don't take scheduled slots
        gate.set()
        await _drain(s)

    @pytest.mark.asyncio
    async def test_cancelled_run_is_neutral(self, tmp_db):
        u = await _user()
        t = await _task(u["id"])
        gate = asyncio.Event()
        s = sched.TaskScheduler(_fake_launcher([], gate=gate))
        res = await s.run_now(t)
        await asyncio.sleep(0)
        assert run_registry.cancel_run(res["conversation_id"])
        await _drain(s)
        [run] = await db_mod.list_task_runs(t["id"])
        assert run["status"] == "cancelled" and run["read"] is True
        got = await db_mod.get_scheduled_task(t["id"])
        assert got["consecutive_failures"] == 0 and got["last_status"] == "cancelled"

    @pytest.mark.asyncio
    async def test_invalid_stored_schedule_disables(self, tmp_db):
        u = await _user()
        t = await _task(u["id"], schedule={"type": "weekly", "days": [], "time": "08:00"},
                        next_run_at="2026-10-21T00:00:00+00:00")
        s = sched.TaskScheduler(_fake_launcher([]))
        await s.tick(_utc(2026, 10, 21, 0, 0, 5))
        got = await db_mod.get_scheduled_task(t["id"])
        assert got["enabled"] is False and "无效" in got["disabled_reason"]

    @pytest.mark.asyncio
    async def test_loop_starts_wakes_and_stops(self, tmp_db):
        u = await _user()
        calls = []
        s = sched.TaskScheduler(_fake_launcher(calls), tick_seconds=30)
        s.start()
        await asyncio.sleep(0.05)
        past = sched.to_iso(sched.utcnow() - timedelta(seconds=5))
        await _task(u["id"], next_run_at=past)
        s.wake()
        for _ in range(100):
            if calls:
                break
            await asyncio.sleep(0.02)
        assert len(calls) == 1
        await _drain(s)
        await s.stop()


# ── Prompt + registry ──────────────────────────────────────────────────────


class TestPromptAndRegistry:
    def test_scheduled_section(self):
        plain = get_system_prompt()
        assert "Scheduled Task Run" not in plain
        p = get_system_prompt(human_ask_available=False,
                              scheduled_task={"name": "每日\n简报", "fired_at": "2026-10-21 08:00", "continuing": False})
        assert "Scheduled Task Run (unattended)" in p and "「每日 简报」" in p
        assert "dra-ask \"question\"" not in p  # the ask section is gone
        assert "Earlier runs of this same task" not in p
        cont = get_system_prompt(has_history=True, human_ask_available=False,
                                 scheduled_task={"name": "x", "continuing": True})
        assert "Earlier runs of this same task" in cont

    @pytest.mark.asyncio
    async def test_unattended_run_broker_is_unavailable(self):
        async def agen():
            yield "data: [DONE]\n\n"

        run = run_registry.start_run("c-unattended", agen(), human_available=False)
        ans = await run.human.request("question", "which?", timeout=5)
        assert ans.status == "unavailable"
        await asyncio.wait([run.task])
        assert run_registry.Run("c2").human.available is True


# ── Launcher + endpoints (FastAPI module) ─────────────────────────────────

from routers import research, tasks
from tests.app_entry import entry as _main


@pytest.fixture
def captured_stream(monkeypatch):
    """Replace the agent with a canned turn and record what it was given."""
    seen = {}

    async def fake_stream(**kw):
        seen.update(kw)
        yield _ev({"type": "complete", "answer": "结果", "ok": True, "segments": []})
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(tasks, "_stream_with_persistence", fake_stream)
    return seen


class TestLauncher:
    @pytest.mark.asyncio
    async def test_new_mode_creates_conversation_per_run(self, tmp_db, captured_stream):
        mod = _main()
        u = await _user()
        t = await _task(u["id"])
        cid1, run1 = await mod._launch_scheduled_turn(t, "manual")
        await asyncio.wait([run1.task])
        cid2, run2 = await mod._launch_scheduled_turn(t, "manual")
        await asyncio.wait([run2.task])
        assert cid1 != cid2
        conv = await db_mod.get_conversation(cid1)
        assert conv["user_id"] == u["id"] and conv["scheduled_task_id"] == t["id"]
        assert conv["title"].startswith("每日简报 · ")
        [msg] = await db_mod.get_messages(cid1)
        assert msg["role"] == "user" and msg["source"] == "scheduled" and msg["content"] == t["prompt"]
        # Unattended: no dra-ask, the scheduled contract, no history.
        sysmsg = captured_stream["history"][0]["content"]
        assert "Scheduled Task Run" in sysmsg and len(captured_stream["history"]) == 1
        assert run1.human.available is False

    @pytest.mark.asyncio
    async def test_continue_mode_reuses_conversation_with_history(self, tmp_db, captured_stream):
        mod = _main()
        u = await _user()
        t = await _task(u["id"], mode="continue")
        cid1, run1 = await mod._launch_scheduled_turn(t, "schedule")
        await asyncio.wait([run1.task])
        t = await db_mod.get_scheduled_task(t["id"])
        assert t["conversation_id"] == cid1
        await db_mod.add_message(cid1, "assistant", "上次的结论",
                                 files_url=json.dumps({"outputs/r.md": "https://x/r.md"}))
        await db_mod.add_message(cid1, "assistant", "失败的叙述", error="boom")
        cid2, run2 = await mod._launch_scheduled_turn(t, "schedule")
        await asyncio.wait([run2.task])
        assert cid2 == cid1
        hist = captured_stream["history"]
        assert [h["role"] for h in hist] == ["system", "user", "assistant"]
        assert hist[2]["content"] == "上次的结论"  # errored row skipped
        assert "Earlier runs of this same task" in hist[0]["content"]
        assert captured_stream["prior_files"] == {"outputs/r.md": "https://x/r.md"}

    @pytest.mark.asyncio
    async def test_busy_conversation_is_skipped(self, tmp_db, captured_stream):
        mod = _main()
        u = await _user()
        t = await _task(u["id"], mode="continue")
        conv = await db_mod.create_conversation("c", u["id"], scheduled_task_id=t["id"])
        await db_mod.update_scheduled_task(t["id"], touch=False, conversation_id=conv["id"])
        gate = asyncio.Event()

        async def busy():
            await gate.wait()
            yield "data: [DONE]\n\n"

        run_registry.start_run(conv["id"], busy())
        with pytest.raises(sched.RunSkipped):
            await mod._launch_scheduled_turn(await db_mod.get_scheduled_task(t["id"]), "schedule")
        assert await db_mod.get_messages(conv["id"]) == []  # nothing persisted
        gate.set()


class TestTaskConnectors:
    """A task uses only the connectors it selected — none unless it does."""

    @pytest_asyncio.fixture
    async def env(self, tmp_db, captured_stream):
        mod = _main()
        s = sched.TaskScheduler(mod._launch_scheduled_turn)
        sched.set_scheduler(s)
        a, b = await _user("a"), await _user("b")
        notes = await db_mod.create_mcp_server(a["id"], "notes", "https://n.example.com/mcp", "笔记", None, None, None)
        repo = await db_mod.create_mcp_server(a["id"], "repo", "https://r.example.com/mcp", "代码", None, None, None)
        foreign = await db_mod.create_mcp_server(b["id"], "foreign", "https://f.example.com/mcp", "", None, None, None)
        yield mod, (a["id"], "a"), notes["id"], repo["id"], foreign["id"], captured_stream
        await _drain(s)
        sched.set_scheduler(None)

    def _body(self, mod, **kw):
        return mod.ScheduledTaskCreate(name="写笔记", prompt="整理并写入", timezone="Asia/Shanghai",
                                       schedule={"type": "daily", "time": "08:00"}, **kw)

    @pytest.mark.asyncio
    async def test_default_is_none_and_the_agent_is_told(self, env):
        mod, a, notes, repo, foreign, seen = env
        task = (await mod.create_scheduled_task_endpoint(self._body(mod), a))["task"]
        assert task["connectors"] == []
        _, run = await mod._launch_scheduled_turn(await db_mod.get_scheduled_task(task["id"]), "manual")
        await asyncio.wait([run.task])
        assert seen["mcp"].servers == []
        prompt = seen["history"][0]["content"]
        assert "**notes** — not selected for this scheduled task" in prompt
        assert "| `dra-mcp ACTION` |" not in prompt

    @pytest.mark.asyncio
    async def test_a_fire_gets_only_what_was_selected(self, env):
        mod, a, notes, repo, foreign, seen = env
        task = (await mod.create_scheduled_task_endpoint(self._body(mod, connectors=[notes]), a))["task"]
        _, run = await mod._launch_scheduled_turn(await db_mod.get_scheduled_task(task["id"]), "schedule")
        await asyncio.wait([run.task])
        assert [s["name"] for s in seen["mcp"].servers] == ["notes"]
        prompt = seen["history"][0]["content"]
        assert "**notes** — 笔记" in prompt and "**repo** — not selected" in prompt

    @pytest.mark.asyncio
    async def test_create_and_patch_keep_only_the_owners_connectors(self, env):
        mod, a, notes, repo, foreign, seen = env
        body = self._body(mod, connectors=[repo, foreign, "gone", notes])
        task = (await mod.create_scheduled_task_endpoint(body, a))["task"]
        assert task["connectors"] == sorted([notes, repo])

        out = await mod.update_scheduled_task_endpoint(
            task["id"], mod.ScheduledTaskUpdate(connectors=[foreign, repo]), a)
        assert out["task"]["connectors"] == [repo]

        # A patch that does not mention them leaves them alone.
        out = await mod.update_scheduled_task_endpoint(task["id"], mod.ScheduledTaskUpdate(name="改名"), a)
        assert out["task"]["connectors"] == [repo]

        out = await mod.update_scheduled_task_endpoint(task["id"], mod.ScheduledTaskUpdate(connectors=[]), a)
        assert out["task"]["connectors"] == []

    @pytest.mark.asyncio
    async def test_a_connector_deleted_since_is_simply_gone(self, env):
        mod, a, notes, repo, foreign, seen = env
        task = (await mod.create_scheduled_task_endpoint(self._body(mod, connectors=[notes]), a))["task"]
        await db_mod.delete_mcp_server(notes)
        _, run = await mod._launch_scheduled_turn(await db_mod.get_scheduled_task(task["id"]), "manual")
        await asyncio.wait([run.task])
        assert seen["mcp"].servers == []
        assert [u["name"] for u in seen["mcp"].unavailable] == ["repo"]


class TestEndpoints:
    @pytest_asyncio.fixture
    async def env(self, tmp_db, captured_stream):
        mod = _main()
        s = sched.TaskScheduler(mod._launch_scheduled_turn)
        sched.set_scheduler(s)
        a, b = await _user("a"), await _user("b")
        yield mod, s, (a["id"], "a"), (b["id"], "b")
        await _drain(s)
        sched.set_scheduler(None)

    @pytest.mark.asyncio
    async def test_create_list_update_delete(self, env):
        mod, s, a, b = env
        body = mod.ScheduledTaskCreate(name="早报", prompt="今天的新闻",
                                       schedule={"type": "daily", "time": "08:00"},
                                       timezone="Asia/Shanghai")
        task = (await mod.create_scheduled_task_endpoint(body, a))["task"]
        assert task["next_run_at"] and task["running"] is False

        listed = await mod.list_scheduled_tasks_endpoint(a)
        assert [t["id"] for t in listed["tasks"]] == [task["id"]]
        assert listed["limits"]["max_tasks"] == mod.config.scheduled_max_tasks_per_user
        assert (await mod.list_scheduled_tasks_endpoint(b))["tasks"] == []

        # Ownership: another user gets a 404 on every task-scoped endpoint.
        for call in (
            mod.get_scheduled_task_endpoint(task["id"], b),
            mod.update_scheduled_task_endpoint(task["id"], mod.ScheduledTaskUpdate(name="x"), b),
            mod.delete_scheduled_task_endpoint(task["id"], b),
            mod.run_scheduled_task_endpoint(task["id"], b),
        ):
            with pytest.raises(HTTPException) as ei:
                await call
            assert ei.value.status_code == 404

        paused = (await mod.update_scheduled_task_endpoint(
            task["id"], mod.ScheduledTaskUpdate(enabled=False), a))["task"]
        assert paused["enabled"] is False and paused["next_run_at"] is None
        moved = (await mod.update_scheduled_task_endpoint(
            task["id"], mod.ScheduledTaskUpdate(enabled=True, schedule={"type": "weekly", "days": [0], "time": "09:00"}), a))["task"]
        assert moved["enabled"] and moved["schedule"]["type"] == "weekly" and moved["next_run_at"]

        detail = await mod.get_scheduled_task_endpoint(task["id"], a)
        assert len(detail["upcoming"]) == 3 and detail["runs"] == []

        assert (await mod.delete_scheduled_task_endpoint(task["id"], a)) == {"ok": True}
        assert (await mod.list_scheduled_tasks_endpoint(a))["tasks"] == []

    @pytest.mark.asyncio
    async def test_validation_errors_are_400(self, env):
        mod, s, a, b = env
        for kw in (
            dict(schedule={"type": "once", "run_at": "2020-01-01T08:00"}),
            dict(schedule={"type": "daily", "time": "25:00"}),
            dict(schedule={"type": "daily", "time": "08:00"}, timezone="Nowhere/X"),
        ):
            body = mod.ScheduledTaskCreate(name="n", prompt="p", **kw)
            with pytest.raises(HTTPException) as ei:
                await mod.create_scheduled_task_endpoint(body, a)
            assert ei.value.status_code == 400
        with pytest.raises(HTTPException) as ei:
            await mod.preview_schedule_endpoint(
                mod.SchedulePreviewRequest(schedule={"type": "interval", "hours": 0}), a)
        assert ei.value.status_code == 400
        ok = await mod.preview_schedule_endpoint(
            mod.SchedulePreviewRequest(schedule={"type": "daily", "time": "08:00"}, count=50), a)
        assert len(ok["next_runs"]) == 10

    @pytest.mark.asyncio
    async def test_task_limit(self, env, monkeypatch):
        mod, s, a, b = env
        monkeypatch.setattr(tasks.config, "scheduled_max_tasks_per_user", 1)
        body = mod.ScheduledTaskCreate(name="n", prompt="p", schedule={"type": "daily", "time": "08:00"})
        await mod.create_scheduled_task_endpoint(body, a)
        with pytest.raises(HTTPException) as ei:
            await mod.create_scheduled_task_endpoint(body, a)
        assert ei.value.status_code == 400
        await mod.create_scheduled_task_endpoint(body, b)  # per user

    @pytest.mark.asyncio
    async def test_run_now_inbox_and_read(self, env):
        mod, s, a, b = env
        body = mod.ScheduledTaskCreate(name="早报", prompt="今天的新闻",
                                       schedule={"type": "daily", "time": "08:00"})
        task = (await mod.create_scheduled_task_endpoint(body, a))["task"]
        res = await mod.run_scheduled_task_endpoint(task["id"], a)
        assert res["conversation_id"]
        await _drain(s)
        inbox = await mod.scheduled_inbox_endpoint(a)
        assert inbox["unread_count"] == 1 and inbox["unread"][0]["status"] == "succeeded"
        assert (await mod.scheduled_inbox_endpoint(b))["unread_count"] == 0
        # The conversation is the user's: listed, owned, and it opens.
        conv = await mod.get_conversation_endpoint(res["conversation_id"], a)
        assert conv["conversation"]["scheduled_task_id"] == task["id"]
        await mod.scheduled_inbox_read_endpoint(
            mod.InboxReadRequest(conversation_id=res["conversation_id"]), a)
        assert (await mod.scheduled_inbox_endpoint(a))["unread_count"] == 0


# ── Review fixes ───────────────────────────────────────────────────────────


class TestReviewFixes:
    @pytest.mark.asyncio
    async def test_run_now_during_tick_advance_cannot_double_start(self, tmp_db, monkeypatch):
        # The tick's next_run_at write yields to the loop; a 立即运行 landing
        # there used to pass is_running and start the task a second time.
        u = await _user()
        t = await _task(u["id"], next_run_at="2026-10-21T00:00:00+00:00")
        calls = []
        gate = asyncio.Event()
        s = sched.TaskScheduler(_fake_launcher(calls, gate=asyncio.Event()))
        real_update = db_mod.update_scheduled_task
        entered = asyncio.Event()

        async def slow_update(*a, **kw):
            entered.set()
            await gate.wait()
            return await real_update(*a, **kw)

        monkeypatch.setattr(db_mod, "update_scheduled_task", slow_update)
        tick = asyncio.ensure_future(s.tick(_utc(2026, 10, 21, 0, 0, 5)))
        await entered.wait()
        with pytest.raises(sched.RunSkipped):
            await s.run_now(t)
        gate.set()
        await tick
        assert len(calls) == 1
        for a in s._active.values():
            a["watcher"].cancel()

    @pytest.mark.asyncio
    async def test_sleep_ignores_overdue_tasks_waiting_for_a_slot(self, tmp_db):
        u = await _user()
        await _task(u["id"], next_run_at=sched.to_iso(sched.utcnow() - timedelta(minutes=5)))
        await _task(u["id"], next_run_at=sched.to_iso(sched.utcnow() + timedelta(seconds=5)))
        s = sched.TaskScheduler(_fake_launcher([]), tick_seconds=20)
        assert await s._sleep_seconds() <= 6

    @pytest.mark.asyncio
    async def test_failed_launch_leaves_no_conversation(self, tmp_db, captured_stream, monkeypatch):
        mod = _main()
        u = await _user()
        t = await _task(u["id"])

        def boom(*a, **kw):
            raise RuntimeError("prompt failed")

        # The prompt is built by research._system_prompt_for (shared with the
        # chat endpoint, so a turn waiting for a workspace save can rebuild it).
        monkeypatch.setattr(research, "get_system_prompt", boom)
        with pytest.raises(RuntimeError):
            await mod._launch_scheduled_turn(t, "manual")
        assert await db_mod.list_conversations(u["id"]) == []


def test_server_history_char_cap_drops_oldest():
    mod = _main()
    rows = [{"role": "user", "content": "q1"}, {"role": "assistant", "content": "a" * 50},
            {"role": "user", "content": "q2"}, {"role": "assistant", "content": "b" * 30}]
    hist, _ = mod._server_history(rows, max_chars=40)
    assert [h["content"] for h in hist] == ["q2", "b" * 30]
    hist, _ = mod._server_history(rows)
    assert len(hist) == 4


class TestInboxEvents:
    """Live events: a scheduled run reaches the owner's inbox when it starts
    (in-flight list) and when it is booked (unread result) — and a failed
    launch, which produces an unread failure without any run."""

    @pytest.mark.asyncio
    async def test_start_and_finish_reach_the_owner(self, tmp_db):
        from core import user_events
        u = await _user()
        t = await _task(u["id"], next_run_at="2026-10-21T00:00:00+00:00")
        sub = user_events._Subscriber()
        user_events._subs[u["id"]] = {sub}
        try:
            gate = asyncio.Event()
            s = sched.TaskScheduler(_fake_launcher([], gate=gate))
            await s.tick(_utc(2026, 10, 21, 0, 0, 30))

            def types():
                out = []
                while not sub.queue.empty():
                    out.append(json.loads(sub.queue.get_nowait()[6:])["type"])
                return out

            assert types().count("inbox") == 1
            gate.set()
            await _drain(s)
            assert types().count("inbox") == 1

            s2 = sched.TaskScheduler(_fake_launcher([], boom=True))
            with pytest.raises(RuntimeError):
                await s2.run_now(t)
            assert types() == ["inbox"]
        finally:
            user_events._subs.clear()


@pytest.mark.asyncio
async def test_scheduled_turn_uses_default_reasoning_effort(tmp_db, captured_stream):
    # No composer, no ThinkingBadge: an unattended turn passes no effort, and
    # the loop falls back to the model's own default (config.MODEL_SPECS).
    from agent import agent_loop
    from core.config import config, default_reasoning_effort
    mod = _main()
    u = await _user()
    t = await _task(u["id"])
    _, run = await mod._launch_scheduled_turn(t, "manual")
    await asyncio.wait([run.task])
    assert captured_stream.get("reasoning_effort") is None
    loop = agent_loop.AgentLoop(user_question="q", history=[], model_name=config.model_name)
    assert loop.reasoning_effort == default_reasoning_effort(config.model_name)
