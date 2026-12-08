"""Javis main line (javis.py, javis_db.py, routers/javis.py, dra-notify /
dra-later): intake, the worker, notices, follow-ups, the scheduler's `javis`
mode, the prompt."""

import asyncio
import importlib.util
import json
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
import pytest_asyncio
from fastapi import HTTPException

from agent import agent_loop as al
from agent.markers import _command_invokes_tool
from agent.prompts import get_system_prompt, javis_turn_context
from core import db as db_mod, run_registry, user_events
from core.config import config
from features import scheduler as sched
from javis import javis, javis_db

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest_asyncio.fixture
async def tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "conversations.db"))
    monkeypatch.setattr(config, "upload_file_path", str(tmp_path / "uploads") + "/")
    os.makedirs(tmp_path / "uploads", exist_ok=True)
    await db_mod.init_db()


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    run_registry._runs.clear()
    monkeypatch.setattr(javis, "_worker", None)
    yield
    run_registry._runs.clear()


def _ev(payload):
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


async def _owner(name="ada"):
    return (await db_mod.create_user(name, "x"))["id"]


def _load_cli(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, "cli_tools", f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ── DB layer ─────────────────────────────────────────────────────────────

class TestEventsDb:
    @pytest.mark.asyncio
    async def test_dedup_claim_release_requeue(self, tmp_db):
        o = await _owner()
        a = await javis_db.insert_event(o, "timer", "reminder", {"note": "a"}, "task:x:1")
        assert a and await javis_db.insert_event(o, "timer", "reminder", {"note": "a"}, "task:x:1") is None
        await javis_db.insert_event(o, "timer", "schedule", {"note": "b"}, "task:y:1")
        claimed = await javis_db.claim_pending(o, 10)
        assert [e["id"] for e in claimed][0] == a and all(e["attempts"] == 1 for e in claimed)
        assert await javis_db.claim_pending(o, 10) == []
        # A crash: requeued twice more, then failed on the third boot.
        for expected in ("pending", "pending", "failed"):
            assert await javis_db.requeue_interrupted(3) == 2
            rows = await javis_db.list_events(o)
            assert {r["status"] for r in rows} == {expected}
            if expected == "pending":
                await javis_db.claim_pending(o, 10)
        assert await javis_db.pending_owners() == []

    @pytest.mark.asyncio
    async def test_notifications(self, tmp_db):
        o = await _owner()
        other = await _owner("guest")
        a = await javis_db.add_notification(o, "第一条", None)
        b = await javis_db.add_notification(o, "第二条", None)
        await javis_db.add_notification(other, "别人的", None)
        assert [n["id"] for n in await javis_db.list_notifications(o, unread_only=True)] == [b, a]
        assert await javis_db.count_unread_notifications(o) == 2
        assert await javis_db.mark_notifications_read(o, [a]) == 1
        assert await javis_db.mark_notifications_read(o, [a]) == 0
        assert await javis_db.mark_notifications_read(o) == 1
        assert await javis_db.count_unread_notifications(o) == 0
        assert len(await javis_db.list_notifications(o)) == 2      # history kept
        assert await javis_db.count_unread_notifications(other) == 1


# ── main line, rendering ─────────────────────────────────────────────────

class TestMainline:
    @pytest.mark.asyncio
    async def test_first_account_owns_a_pinned_main_line(self, tmp_db):
        o = await _owner("ada")
        await _owner("guest")
        assert await javis.owner_id() == o
        conv = await javis.mainline(o)
        assert conv["pinned"] and conv["title"] == "Javis"
        assert (await javis.mainline(o))["id"] == conv["id"]
        assert await javis.is_mainline(conv)
        other = await db_mod.create_conversation("x", o)
        assert not await javis.is_mainline(other)
        # A deleted main line is re-created.
        await db_mod.delete_conversation(conv["id"])
        assert (await javis.mainline(o))["id"] != conv["id"]

    def test_render_batch(self):
        events = [
            {"source": "timer", "kind": "reminder", "attempts": 2, "created_at": "2026-11-16T07:00:00+00:00",
             "payload": {"note": "跟进 X", "scheduled_for": "2026-11-16T01:00:00+00:00"}},
            {"source": "timer", "kind": "schedule", "attempts": 1, "created_at": "2026-11-16T07:00:00+00:00",
             "payload": {"name": "早报", "note": "今天的新闻"}},
        ]
        text, source, uploads = javis.render_batch(events)
        assert source == "event" and uploads == []
        assert text.startswith("[系统]")                       # one event was interrupted before
        assert "[定时提醒 · 11-16 09:00]" in text and "跟进 X" in text
        assert "[定时任务「早报」" in text


# ── the worker ───────────────────────────────────────────────────────────

def _fake_launch(calls, *, ok=True, gate=None):
    async def launch(owner, conv, events):
        calls.append([e["id"] for e in events])

        async def agen():
            if gate is not None:
                await gate.wait()
            yield _ev({"type": "complete", "answer": "done", "ok": ok, **({} if ok else {"error": "model down"})})
            yield "data: [DONE]\n\n"
        return run_registry.start_run(conv["id"], agen(), human_available=True, owner=owner)
    return launch


async def _due(owner):
    """The backoff is over."""
    async with db_mod._connect() as d:
        await d.execute("UPDATE javis_events SET retry_at = '2000-01-01T00:00:00+00:00' WHERE owner = ?", (owner,))
        await d.commit()


async def _settle(worker):
    for _ in range(50):
        if not worker._watchers:
            return
        await asyncio.gather(*list(worker._watchers.values()), return_exceptions=True)


class TestWorker:
    @pytest.mark.asyncio
    async def test_pending_events_become_one_turn(self, tmp_db, monkeypatch):
        o = await _owner()
        calls = []
        monkeypatch.setattr(javis, "launch_turn", _fake_launch(calls))
        await javis_db.insert_event(o, "timer", "reminder", {"note": "a"}, "task:1")
        await javis_db.insert_event(o, "timer", "schedule", {"note": "b"}, "task:2")
        w = javis.JavisWorker()
        await w.tick()
        await _settle(w)
        assert len(calls) == 1 and len(calls[0]) == 2
        assert {e["status"] for e in await javis_db.list_events(o)} == {"done"}

    @pytest.mark.asyncio
    async def test_a_failed_turn_is_tried_again_later_then_the_owner_hears(self, tmp_db, monkeypatch):
        """javis.md §P3.38."""
        o = await _owner()
        calls = []
        monkeypatch.setattr(config, "javis_native_notify", False)
        monkeypatch.setattr(javis, "launch_turn", _fake_launch(calls, ok=False))
        await javis_db.insert_event(o, "task", "done", {"title": "报告"}, "task:1")
        w = javis.JavisWorker()
        for n in range(1, config.javis_event_max_attempts):
            await w.tick()
            await _settle(w)
            (ev,) = await javis_db.list_events(o)
            assert ev["status"] == "pending" and ev["attempts"] == n and "model down" in ev["error"]
            await w.tick()
            assert len(calls) == n and await javis_db.pending_owners() == []      # backing off
            assert await javis_db.list_notifications(o) == []
            text, _, _ = javis.render_batch([{**ev, "attempts": ev["attempts"] + 1}])
            assert text.startswith("[系统] 上一次处理下面这些事件时出错了（") and "model down" in text
            await _due(o)
        await w.tick()
        await _settle(w)
        (ev,) = await javis_db.list_events(o)
        assert ev["status"] == "failed" and len(calls) == config.javis_event_max_attempts
        (n,) = await javis_db.list_notifications(o)
        assert "任务完成「报告」" in n["text"] and "model down" in n["text"]

    @pytest.mark.asyncio
    async def test_backoff_grows(self, tmp_db):
        from datetime import datetime, timezone
        o = await _owner()
        await javis_db.insert_event(o, "timer", "reminder", {"note": "a"}, "task:1")
        waits = []
        for _ in range(4):
            (ev,) = await javis_db.claim_pending(o, 10)
            await javis_db.release_events([ev["id"]], 9, "x", delays=(60, 300))
            async with db_mod._connect() as d:
                at = (await (await d.execute("SELECT retry_at FROM javis_events")).fetchone())[0]
            waits.append(round((datetime.fromisoformat(at) - datetime.now(timezone.utc)).total_seconds(), -1))
            await _due(o)
        assert waits == [60, 300, 300, 300]

    @pytest.mark.asyncio
    async def test_an_event_on_its_last_try_goes_alone(self, tmp_db):
        o = await _owner()
        for k in "abc":
            await javis_db.insert_event(o, "timer", "reminder", {"note": k}, k)
        async with db_mod._connect() as d:
            await d.execute("UPDATE javis_events SET attempts = 3 WHERE dedup_key = 'b'")
            await d.commit()
        keys = lambda evs: [e["payload"]["note"] for e in evs]
        assert keys(await javis_db.claim_pending(o, 10, 4)) == ["a"]
        assert keys(await javis_db.claim_pending(o, 10, 4)) == ["b"]
        assert keys(await javis_db.claim_pending(o, 10, 4)) == ["c"]

    @pytest.mark.asyncio
    async def test_a_busy_main_line_costs_no_attempt(self, tmp_db, monkeypatch):
        o = await _owner()

        async def busy(*a):
            raise run_registry.RunConflict("x")
        monkeypatch.setattr(javis, "launch_turn", busy)
        await javis_db.insert_event(o, "timer", "reminder", {"note": "a"}, "task:1")
        await javis.JavisWorker().tick()
        (ev,) = await javis_db.list_events(o)
        assert ev["status"] == "pending" and ev["attempts"] == 0

    @pytest.mark.asyncio
    async def test_an_attempt_that_did_nothing_leaves_no_turn(self, tmp_db):
        o = await _owner()
        main = (await javis.mainline(o))["id"]
        rows = lambda: db_mod.get_messages(main)
        await db_mod.add_message(main, "user", "你好")
        await db_mod.add_message(main, "assistant", "在")
        await db_mod.add_message(main, "user", "[任务完成]", source="event")
        await db_mod.add_message(main, "assistant", "", error="docker down", segments="[]")
        await javis._drop_empty_attempt(main)
        assert [r["content"] for r in await rows()] == ["你好", "在"]
        # One that ran a command is a record the retry needs; a typed turn is the owner's.
        await db_mod.add_message(main, "user", "[任务完成]", source="event")
        await db_mod.add_message(main, "assistant", "", error="x", segments='[{"type": "tool_call", "command": "ls"}]')
        await javis._drop_empty_attempt(main)
        assert len(await rows()) == 4
        await db_mod.add_message(main, "user", "在吗")
        await db_mod.add_message(main, "assistant", "", error="x")
        await javis._drop_empty_attempt(main)
        assert len(await rows()) == 6

    @pytest.mark.asyncio
    async def test_given_up_at_boot_is_told_too(self, tmp_db, monkeypatch):
        o = await _owner()
        monkeypatch.setattr(config, "javis_native_notify", False)
        await javis_db.insert_event(o, "watch", "trigger", {"note": "盯价"}, "w")
        gone = []
        for _ in range(2):
            await javis_db.claim_pending(o, 10)
            await javis_db.requeue_interrupted(2, gone)
        await javis._tell_failed(gone)
        (n,) = await javis_db.list_notifications(o)
        assert "盯梢「盯价」" in n["text"]

    @pytest.mark.asyncio
    async def test_launch_failure_requeues_then_fails(self, tmp_db, monkeypatch):
        o = await _owner()

        async def boom(*a):
            raise RuntimeError("no docker")
        monkeypatch.setattr(javis, "launch_turn", boom)
        await javis_db.insert_event(o, "timer", "reminder", {"note": "b"}, "task:1")
        w = javis.JavisWorker()
        monkeypatch.setattr(config, "javis_native_notify", False)
        for _ in range(config.javis_event_max_attempts):
            await w.tick()
            await _due(o)
        ev = (await javis_db.list_events(o))[0]
        assert ev["status"] == "failed" and "no docker" in ev["error"]

    @pytest.mark.asyncio
    async def test_events_wait_while_a_turn_runs(self, tmp_db, monkeypatch):
        o = await _owner()
        gate = asyncio.Event()
        calls = []
        monkeypatch.setattr(javis, "launch_turn", _fake_launch(calls, gate=gate))
        await javis_db.insert_event(o, "timer", "reminder", {"note": "a"}, "task:1")
        w = javis.JavisWorker()
        await w.tick()
        await javis_db.insert_event(o, "timer", "reminder", {"note": "b"}, "task:2")
        await w.tick()
        assert len(calls) == 1                                   # the second waits
        gate.set()
        await _settle(w)
        await w.tick()
        await _settle(w)
        assert len(calls) == 2 and {e["status"] for e in await javis_db.list_events(o)} == {"done"}


# ── dra-notify / dra-later ───────────────────────────────────────────────

class TestTools:
    @pytest.mark.asyncio
    async def test_only_in_the_main_line(self, tmp_db):
        o = await _owner()
        other = await db_mod.create_conversation("x", o)
        code, text = await javis.tool_call(other["id"], {"tool": "notify", "text": "hi"}, {})
        assert code == 2 and "main line" in text
        code, _ = await javis.tool_call(None, {"tool": "later", "action": "list"}, {})
        assert code == 2

    @pytest.mark.asyncio
    async def test_notify_stores_publishes_and_caps(self, tmp_db, monkeypatch):
        o = await _owner()
        conv = await javis.mainline(o)
        published = []
        monkeypatch.setattr(user_events, "publish", lambda owner, t, **kw: published.append((owner, t, kw)))
        state = {}
        code, text = await javis.tool_call(conv["id"], {"tool": "notify", "text": "报告好了，先生。"}, state)
        assert code == 0 and "Notice sent" in text
        (n,) = await javis_db.list_notifications(o)
        assert n["text"] == "报告好了，先生。" and n["conversation_id"] == conv["id"]
        assert published == [(o, "javis", {"notification_id": n["id"]})]
        monkeypatch.setattr(config, "javis_notify_max_per_turn", 1)
        code, text = await javis.tool_call(conv["id"], {"tool": "notify", "text": "again"}, state)
        assert code == 2 and "limit" in text
        code, _ = await javis.tool_call(conv["id"], {"tool": "notify", "text": "  "}, {})
        assert code == 2

    @pytest.mark.asyncio
    async def test_later_add_list_cancel(self, tmp_db):
        o = await _owner()
        conv = await javis.mainline(o)
        code, text = await javis.tool_call(conv["id"], {"tool": "later", "action": "add", "in": "2h",
                                                         "note": "跟进 X 的回复"}, {})
        assert code == 0 and "Follow-up" in text
        (task,) = await javis_db.agent_followups(o)
        assert task["conversation_mode"] == "javis" and task["created_by"] == "agent"
        assert task["schedule"]["type"] == "once" and task["prompt"] == "跟进 X 的回复"
        code, text = await javis.tool_call(conv["id"], {"tool": "later", "action": "list"}, {})
        assert task["id"] in text
        info = await javis.prompt_info(conv)
        assert info["followups"][0]["id"] == task["id"]
        # The user's own tasks cannot be cancelled with it.
        mine = await db_mod.create_scheduled_task(o, "n", "p", {"type": "daily", "time": "08:00"},
                                                  "Asia/Shanghai", "new", True, None)
        code, _ = await javis.tool_call(conv["id"], {"tool": "later", "action": "cancel", "id": mine["id"]}, {})
        assert code == 2
        code, _ = await javis.tool_call(conv["id"], {"tool": "later", "action": "cancel", "id": task["id"]}, {})
        assert code == 0 and await javis_db.agent_followups(o) == []

    def test_parse_when(self):
        now = datetime(2026, 11, 16, 7, 0, 30, tzinfo=timezone.utc)   # 15:00:30 Shanghai
        assert javis.parse_when(None, "30m", now).strftime("%H:%M") == "15:31"
        assert javis.parse_when("2026-11-20 09:00", None, now).strftime("%Y-%m-%d %H:%M") == "2026-11-20 09:00"
        for at, within in (("2026-11-01 09:00", None), (None, "soon"), (None, None), (None, "500d")):
            with pytest.raises(ValueError):
                javis.parse_when(at, within, now)

    def test_cli_stubs(self, capsys):
        notify, later = _load_cli("dra_notify"), _load_cli("dra_later")
        assert notify.main(["任务", "完成"], "dra-notify") == 0
        assert '__DRA_JAVIS__ {"tool": "notify", "text": "任务 完成"}' in capsys.readouterr().err
        # --file: attachments the host checks (javis.md §P3.19); repeatable, capped.
        assert notify.main(["--file", "tasks/ab12cd34/outputs/r.html", "--file", "outputs/a.md", "好了"], "dra-notify") == 0
        assert '"files": ["tasks/ab12cd34/outputs/r.html", "outputs/a.md"]' in capsys.readouterr().err
        assert notify.main(["done", "--file"], "dra-notify") == 2
        assert notify.main([*sum((["--file", f"f{i}"] for i in range(notify.MAX_FILES + 1)), []), "x"], "dra-notify") == 2
        assert notify.MAX_FILES == config.javis_notify_max_files              # drift guard
        assert later.main(["--in", "2h", "check", "X"], "dra-later") == 0
        assert '"action": "add"' in capsys.readouterr().err
        assert later.main(["--in", "2h", "--at", "x", "n"], "dra-later") == 2
        assert later.main(["list"], "dra-later") == 0
        assert later.main(["cancel"], "dra-later") == 2
        os.environ["DRA_IN_SUBAGENT"] = "1"
        try:
            assert notify.main(["x"], "dra-notify") == 2
        finally:
            del os.environ["DRA_IN_SUBAGENT"]


# ── endpoints ────────────────────────────────────────────────────────────

class TestEndpoints:
    @pytest.mark.asyncio
    async def test_owner_only_and_read(self, tmp_db, monkeypatch):
        from routers import javis as api
        o = await _owner()
        guest = await _owner("guest")
        monkeypatch.setattr(user_events, "publish", lambda *a, **k: None)
        with pytest.raises(HTTPException) as e:
            await api.javis_mainline(current=(guest, "guest"))
        assert e.value.status_code == 404
        cid = (await api.javis_mainline(current=(o, "ada")))["conversation_id"]
        await javis.tool_call(cid, {"tool": "notify", "text": "一"}, {})
        await javis.tool_call(cid, {"tool": "notify", "text": "二"}, {})
        out = await api.javis_notifications(unread=True, current=(o, "ada"))
        assert [n["text"] for n in out["notifications"]] == ["二", "一"]
        assert (await api.javis_status(current=(o, "ada")))["unread_notifications"] == 2
        first = out["notifications"][1]["id"]
        marked = await api.javis_notifications_read(api.ReadNotifications(ids=[first]), current=(o, "ada"))
        assert marked["marked"] == 1
        assert (await api.javis_notifications_read(api.ReadNotifications(), current=(o, "ada")))["marked"] == 1
        with pytest.raises(HTTPException):
            await api.javis_notifications(unread=True, current=(guest, "guest"))


# ── agent-loop dispatch ──────────────────────────────────────────────────

class TestLoopDispatch:
    def _loop(self):
        from tests.test_steer_and_background import _loop
        loop = _loop(MagicMock())
        loop.conversation_id = "conv-main"
        return loop

    @pytest.mark.asyncio
    async def test_marker_is_dispatched_only_for_the_invoked_tool(self, monkeypatch):
        loop = self._loop()
        seen = []

        async def tool_call(conv_id, marker, state):
            seen.append((conv_id, marker))
            return 0, "Notice sent."
        monkeypatch.setattr(javis, "tool_call", tool_call)
        marker = '__DRA_JAVIS__ {"tool": "notify", "text": "hi"}'

        async def dispatch(sbx, cmd, **kw):
            return {"exit_code": 0, "stdout": "", "stderr": marker}
        monkeypatch.setattr(al, "dispatch_bash", dispatch)
        out = json.loads(await loop.execute_tool('dra-notify "hi"'))
        assert out["exit_code"] == 0 and "Notice sent" in out["stdout"] and "__DRA_JAVIS__" not in json.dumps(out)
        assert seen == [("conv-main", {"tool": "notify", "text": "hi"})]
        # A page that prints the marker does not send anything.
        await loop.execute_tool("cat page.html")
        # dra-later's command cannot fire a notify marker.
        await loop.execute_tool('dra-later --in 1h "x"')
        assert len(seen) == 1
        out = json.loads(await loop.execute_tool('dra-notify "hi" && echo done'))
        assert out["exit_code"] == 2 and "standalone" in out["stderr"] and len(seen) == 1

    def test_command_gate(self):
        assert _command_invokes_tool('dra-notify "x"', "dra-notify")
        assert not _command_invokes_tool("echo 'dra-notify x'", "dra-notify")


# ── the scheduler's javis mode ───────────────────────────────────────────

class TestSchedulerJavisMode:
    @pytest.mark.asyncio
    async def test_fire_becomes_a_main_line_event(self, tmp_db):
        from routers.tasks import _launch_scheduled_turn
        o = await _owner()
        mine = await db_mod.create_scheduled_task(o, "早报", "今天的新闻", {"type": "daily", "time": "08:00"},
                                                  "Asia/Shanghai", "javis", True,
                                                  "2026-11-16T00:00:00+00:00")
        s = sched.TaskScheduler(_launch_scheduled_turn)
        await s.tick(datetime(2026, 11, 16, 0, 0, 10, tzinfo=timezone.utc))
        (ev,) = await javis_db.list_events(o)
        assert ev["source"] == "timer" and ev["kind"] == "schedule" and ev["payload"]["note"] == "今天的新闻"
        runs = await db_mod.list_task_runs(mine["id"])
        assert runs[0]["status"] == "succeeded" and not s.is_running(mine["id"])
        assert (await db_mod.get_scheduled_task(mine["id"]))["enabled"]

    @pytest.mark.asyncio
    async def test_agent_follow_up_fires_once_and_is_removed(self, tmp_db):
        from routers.tasks import _launch_scheduled_turn
        o = await _owner()
        conv = await javis.mainline(o)
        await javis.tool_call(conv["id"], {"tool": "later", "action": "add", "in": "1h", "note": "看 PR"}, {})
        (task,) = await javis_db.agent_followups(o)
        s = sched.TaskScheduler(_launch_scheduled_turn)
        await s.tick(sched.parse_iso(task["next_run_at"]) + timedelta(seconds=5))
        (ev,) = await javis_db.list_events(o)
        assert ev["kind"] == "reminder" and ev["payload"]["note"] == "看 PR"
        assert await db_mod.get_scheduled_task(task["id"]) is None
        # The same fire replayed after a crash is deduped.
        await javis.enqueue_scheduled(task, "schedule")
        assert len(await javis_db.list_events(o)) == 1

    def test_mode_is_accepted(self):
        assert sched.normalize_task_input({"name": "n", "prompt": "p", "conversation_mode": "javis"})[
            "conversation_mode"] == "javis"


# ── prompt ───────────────────────────────────────────────────────────────

class TestPrompt:
    @pytest.mark.asyncio
    async def test_main_line_prompt(self, tmp_db):
        o = await _owner("ada")
        conv = await javis.mainline(o)
        info = await javis.prompt_info(conv)
        # default persona seeded …; it names nobody and guesses no gender
        assert "怎么称呼" in info["persona"] and "不猜主人的性别" in info["persona"]
        assert (await db_mod.get_memory_file(o, None, javis.PERSONA_FILE))["content"].startswith("# Javis")
        p = get_system_prompt(javis=info)
        assert p.startswith("You are Javis, the always-on personal agent of ada")
        assert "dra-notify" in p and "dra-later" in p and "<persona>" in p
        assert "system notification" in p and "is silent" in p
        assert "never `sleep` in the turn for more than about 30 seconds" in p
        assert "Telegram" not in p and "飞书" not in p
        assert await javis.prompt_info(await db_mod.create_conversation("x", o)) is None
        plain = get_system_prompt()
        assert "Javis" not in plain and plain.startswith("You are a helpful")

    @pytest.mark.asyncio
    async def test_threads_file_is_shown(self, tmp_db):
        from features import memory as memory_mod
        o = await _owner()
        await memory_mod.write_by_user(o, None, javis.THREADS_FILE, "- [2026-11-16] 等 X 回复 · 周五跟进")
        info = await javis.prompt_info(await javis.mainline(o))
        # In the turn context, not the system prompt (which must not change
        # when the threads do — prompt cache).
        assert "等 X 回复" not in get_system_prompt(javis=info)
        assert "等 X 回复" in javis_turn_context(info)


class TestNativeNotify:
    def test_osascript_gets_an_escaped_literal_and_no_shell(self, monkeypatch):
        import subprocess
        calls = []
        monkeypatch.setattr(subprocess, "run", lambda args, **kw: calls.append((args, kw)))
        assert javis.native_notify('到点了 "先生"\\ 喝水\n第二行') is True
        (args, kw), = calls
        assert args[:2] == ["osascript", "-e"] and "shell" not in kw
        assert args[2].startswith('display notification "到点了 \\"先生\\"\\\\ 喝水 第二行" with title "Javis"')

    def test_failure_is_swallowed(self, monkeypatch):
        import subprocess

        def boom(*a, **k):
            raise FileNotFoundError("osascript")
        monkeypatch.setattr(subprocess, "run", boom)
        assert javis.native_notify("x") is False

    @pytest.mark.asyncio
    async def test_notify_fires_it_only_when_enabled(self, tmp_db, monkeypatch):
        o = await _owner()
        conv = await javis.mainline(o)
        fired = []
        monkeypatch.setattr(javis, "native_notify", lambda text: fired.append(text) or True)
        monkeypatch.setattr(config, "javis_native_notify", False)
        await javis.tool_call(conv["id"], {"tool": "notify", "text": "一"}, {})
        monkeypatch.setattr(config, "javis_native_notify", True)
        await javis.tool_call(conv["id"], {"tool": "notify", "text": "二"}, {})
        await asyncio.sleep(0.05)
        assert fired == ["二"]
        # An open web UI shows its own toast / browser notification (whose
        # click opens the main line): no osascript one then.
        monkeypatch.setattr(user_events, "subscriber_count", lambda uid=None: 1 if uid == o else 0)
        code, text = await javis.tool_call(conv["id"], {"tool": "notify", "text": "三"}, {})
        await asyncio.sleep(0.05)
        assert code == 0 and fired == ["二"] and "a toast" in text

    def test_native_notice_says_where_to_look(self, monkeypatch):
        import subprocess
        calls = []
        monkeypatch.setattr(subprocess, "run", lambda args, **kw: calls.append(args))
        javis.native_notify("x")
        assert 'subtitle "在浏览器里打开 Javis 查看"' in calls[0][2]


# ── Main-line context: history window, per-turn TODO.md, workspace prompt ─

def _turns(n):
    out = []
    for i in range(n):
        out += [{"role": "user", "content": f"q{i}"}, {"role": "assistant", "content": f"a{i}"}]
    return out


class TestMainlineContext:
    def test_cap_history(self, monkeypatch):
        monkeypatch.setattr(config, "javis_history_max_messages", 8)
        monkeypatch.setattr(config, "javis_history_max_chars", 10_000)
        monkeypatch.setattr(config, "javis_history_step_messages", 4)
        names = lambda h: [m["content"] for m in javis.cap_history(h)]
        assert names(_turns(3)) == [m["content"] for m in _turns(3)]      # under the cap: everything
        assert names(_turns(10)) == ["q6", "a6", "q7", "a7", "q8", "a8", "q9", "a9"]
        # The start stays put while the line grows by a step, so each turn
        # EXTENDS the previous turn's prompt (prompt cache) …
        assert names(_turns(11)) == ["q8", "a8", "q9", "a9", "q10", "a10"]
        assert names(_turns(12)) == ["q8", "a8", "q9", "a9", "q10", "a10", "q11", "a11"]
        # … then jumps by a step, never below half the window.
        assert names(_turns(13)) == ["q10", "a10", "q11", "a11", "q12", "a12"]
        # A cut never starts on an answer whose question is gone (a cancelled
        # turn left two questions in a row, so the pairs are shifted).
        odd = [{"role": "user", "content": "lost"}] + _turns(10)
        assert names(odd) == ["q8", "a8", "q9", "a9"]
        # The char cap moves the start too, and a step bigger than half the
        # window is clamped.
        monkeypatch.setattr(config, "javis_history_max_messages", 30)
        monkeypatch.setattr(config, "javis_history_max_chars", 3000)
        monkeypatch.setattr(config, "javis_history_step_messages", 100)
        big = [{"role": "user", "content": "x" * 2000}, {"role": "assistant", "content": "y" * 2000},
               {"role": "user", "content": "new"}, {"role": "assistant", "content": "ans"}]
        assert names(big) == ["new", "ans"]
        # One answer bigger than the cap: the newest messages that fit.
        huge = _turns(2) + [{"role": "user", "content": "q"}, {"role": "assistant", "content": "z" * 5000}]
        assert names(huge) == []
        assert javis.cap_history([]) == []

    def test_window_is_a_stable_prefix_most_turns(self, monkeypatch):
        # With the shipped settings, count the turns whose history is NOT an
        # extension of the previous turn's (a cache break): one per step.
        breaks, prev = 0, None
        for n in range(1, 60):
            cur = javis.cap_history(_turns(n))
            if prev is not None and cur[:len(prev)] != prev:
                breaks += 1
            prev = cur
        step_turns = config.javis_history_step_messages // 2
        assert breaks <= (60 // step_turns) + 1 and breaks < 59 // 2

    @pytest.mark.asyncio
    async def test_typed_turns_get_the_window_only_in_the_main_line(self, tmp_db, monkeypatch):
        from routers import research
        monkeypatch.setattr(config, "javis_history_max_messages", 4)
        seen = {}

        async def fake_non_stream_qa(question, history=None, **kw):
            seen[question] = history
            seen[question + ":ctx"] = kw.get("turn_context")
            return {"answer": "ok", "files_url": {}, "pics_url": [], "ok": True}
        monkeypatch.setattr(research, "non_stream_qa", fake_non_stream_qa)
        o = await _owner()
        main = await javis.mainline(o)
        other = await db_mod.create_conversation("x", o)
        for q, conv in (("main", main), ("other", other)):
            await research.deep_research_agent(research.Question(
                user_question=q, conversation_id=conv["id"], history=_turns(10)), (o, "ada"))
        main_h = [m["content"] for m in seen["main"] if m["role"] != "system"]
        assert main_h == ["q8", "a8", "q9", "a9"]
        assert seen["main"][0]["role"] == "system" and "main line's history above" in seen["main"][0]["content"]
        assert len([m for m in seen["other"] if m["role"] != "system"]) == 20
        # The main line's per-turn state rides the turn, not the system prompt.
        assert seen["main:ctx"].startswith("<turn_context>\nNow: ") and seen["other:ctx"] is None
        assert "unattended" not in seen["main:ctx"]

    @pytest.mark.asyncio
    async def test_event_turns_use_the_same_window(self, tmp_db, monkeypatch):
        from routers import research
        monkeypatch.setattr(config, "javis_history_max_messages", 4)
        o = await _owner()
        main = await javis.mainline(o)
        for m in _turns(10):
            await db_mod.add_message(main["id"], m["role"], m["content"])
        seen = {}

        def fake_stream(**kw):
            seen.update(kw)

            async def gen():
                yield ""
            return gen()
        monkeypatch.setattr(research, "_stream_with_persistence", fake_stream)
        monkeypatch.setattr(run_registry, "start_run", lambda *a, **k: "run")
        ev = {"source": "timer", "kind": "reminder", "payload": {"note": "喝水"},
              "created_at": datetime.now(timezone.utc).isoformat(), "id": 1}
        assert await javis.launch_turn(o, main, [ev]) == "run"
        assert [m["content"] for m in seen["history"][1:]] == ["q8", "a8", "q9", "a9"]
        assert "This turn is unattended" in seen["turn_context"]
        assert "unattended" not in seen["history"][0]["content"].split("## You are Javis")[1].split("### Turn context")[0]

    @pytest.mark.asyncio
    async def test_prepare_resets_todo_only_in_the_main_line(self, tmp_db):
        from unittest.mock import AsyncMock
        o = await _owner()
        main = await javis.mainline(o)
        other = await db_mod.create_conversation("x", o)
        for conv, expect in ((main, 1), (other, 0)):
            loop = al.AgentLoop(user_question="提醒我喝水", history=[], conversation_id=conv["id"])
            loop.ctx.initialize_workspace = AsyncMock()
            loop.ctx.reset_todo = AsyncMock()
            loop.ctx.run_housekeeping = AsyncMock(return_value="")
            loop._install_turn_records = AsyncMock()
            loop._prime_todo_baseline = AsyncMock()
            await loop.prepare()
            assert loop.ctx.reset_todo.await_count == expect
            if expect:
                loop.ctx.reset_todo.assert_awaited_with("提醒我喝水")

    @pytest.mark.asyncio
    async def test_the_main_line_workspace_is_swept_at_most_every_few_hours(self, tmp_db, monkeypatch):
        from unittest.mock import AsyncMock

        from javis import javis_workspace
        monkeypatch.setattr(javis_workspace, "_last", {})
        o = await _owner()
        main = await javis.mainline(o)
        other = await db_mod.create_conversation("x", o)
        calls = []
        for conv in (main, main, other):
            loop = al.AgentLoop(user_question="q", history=[], conversation_id=conv["id"])
            loop.ctx.initialize_workspace = AsyncMock()
            loop.ctx.reset_todo = AsyncMock()
            loop.ctx.run_housekeeping = AsyncMock(return_value="temp/a.txt\n./b.txt\n")
            loop._install_turn_records = AsyncMock()
            loop._prime_todo_baseline = AsyncMock()
            await loop.prepare()
            calls.append(loop.ctx.run_housekeeping.await_count)
        # The main line once (the second turn is within the interval), never another conversation.
        assert calls == [1, 0, 0]
        monkeypatch.setattr(javis_workspace, "_last", {main["id"]: -1e9})
        assert javis_workspace.due(main["id"])

    def test_the_sweep_touches_only_scratch_copies_and_caches(self):
        from javis import javis_workspace
        script = javis_workspace.sweep_script()
        assert f"-mmin +{config.javis_sweep_scratch_hours * 60}" in script
        assert f"tasks -mindepth 1 -type f -mtime +{config.javis_sweep_copies_days}" in script
        for kept in ("outputs", "research", "upload", "memories"):
            assert kept not in script
        assert script.count("find -P") == script.count("find ")   # never follows a link
        # The main-line prompt states the same ages.
        from agent import prompts
        assert f"{config.javis_sweep_scratch_hours} hours" in prompts._JAVIS_WORKFLOW
        assert f"`tasks/` {config.javis_sweep_copies_days} days" in prompts._JAVIS_WORKFLOW

    @pytest.mark.asyncio
    async def test_reset_todo_writes_a_fresh_template(self):
        from unittest.mock import AsyncMock

        from sandbox.sandbox_manager import SharedSandboxContext
        ctx = SharedSandboxContext()
        sbx = MagicMock()
        ctx.ensure_sandbox = AsyncMock(return_value=sbx)
        await ctx.reset_todo("提醒我喝水")
        path, text = sbx.files.write.call_args.args
        assert path == "/home/user/TODO.md" and "## Original Task\n\n提醒我喝水" in text

    @pytest.mark.asyncio
    async def test_workspace_prompt_in_the_main_line(self, tmp_db):
        o = await _owner()
        info = await javis.prompt_info(await javis.mainline(o))
        manifest = {"files": {"TODO.md": [1.0, 1], "outputs/r.md": [2.0, 1]}, "total_files": 2}
        p = get_system_prompt(has_history=True, workspace_manifest=manifest, turn_records=True, javis=info)
        assert "starts fresh every main-line turn" in p and "the environment does not" in p
        assert "Read TODO.md" not in p and "Check the current workspace state first" not in p
        assert "main line's history above holds only its latest exchanges" in p
        plain = get_system_prompt(has_history=True, workspace_manifest=manifest, turn_records=True)
        assert "Read TODO.md" in plain and "starts fresh every main-line turn" not in plain
        assert "main line's history" not in plain


class TestTurnContext:
    @pytest.mark.asyncio
    async def test_system_prompt_does_not_change_with_per_turn_state(self, tmp_db):
        """Everything that changes between main-line turns is in the turn
        context; the system prompt (the head of the prompt cache) is the
        same for typed and event turns at any minute, whatever the threads,
        follow-ups, watches, memory files or workspace hold."""
        o = await _owner()
        info = await javis.prompt_info(await javis.mainline(o))
        mem = {"dir": "/home/user/memories", "scopes": ["user"], "core_files": {"user": "profile.md"},
               "core": {}, "files": [{"path": "/home/user/memories/user/javis-threads.md", "size": 120,
                                      "updated": "2026-11-18", "description": "open loops"}],
               "more_files": 0, "auto_write": True}
        ws = {"files": {"TODO.md": [1.0, 1], "outputs/r.md": [2.0, 1]}, "total_files": 2}

        def prompt(i, m, w):
            return get_system_prompt(has_history=True, turn_records=True, javis=i, memory=m, workspace_manifest=w)
        base = prompt(info, mem, ws)
        changed_info = {**info, "now": "2030-01-01 00:00", "unattended": True, "threads": "- [x] 新线索",
                        "followups": [{"id": 9, "due": "2030-01-01 08:00", "note": "n"}],
                        "watches": [{"id": "w1", "what": "url x", "when": "changes", "note": "n", "error": None}]}
        changed_mem = {**mem, "files": [{**mem["files"][0], "size": 999, "updated": "2030-01-01"}]}
        changed_ws = {"files": {**ws["files"], "outputs/new.md": [3.0, 5]}, "total_files": 3, "stale": True}
        assert prompt(changed_info, changed_mem, changed_ws) == base
        ctx = javis_turn_context(changed_info, changed_mem, changed_ws,
                                 {"blocked": {"notion": ["create-page"]}, "unavailable": ["mail"]})
        for part in ("Now: 2030-01-01 00:00", "This turn is unattended", "新线索", "2030-01-01 08:00",
                     "url x", "javis-threads.md", "999", "Workspace now (3 files)", "partly older workspace",
                     "notion: create-page", "mail"):
            assert part in ctx, part
        assert ctx.endswith("</turn_context>")
        # Other conversations keep everything in the system prompt, as before.
        plain = get_system_prompt(has_history=True, memory=mem, workspace_manifest=ws)
        assert "javis-threads.md" in plain and "Read TODO.md" in plain

    def test_loop_appends_it_after_the_question(self):
        loop = al.AgentLoop(user_question="几点了", history=[{"role": "system", "content": "S"}],
                            turn_context="<turn_context>\nNow: x\n</turn_context>")
        assert loop.messages[-1]["content"] == "几点了\n\n<turn_context>\nNow: x\n</turn_context>"
        assert loop.user_question == "几点了"                 # TODO.md, logs: the bare question
        assert al.AgentLoop(user_question="q", history=[]).messages[-1]["content"] == "q"


class TestMainlineRace:
    @pytest.mark.asyncio
    async def test_concurrent_first_requests_make_one_main_line(self, tmp_db):
        # The web UI asks from several places at once on a first load; an
        # unlocked check-then-create made one main line per request.
        o = await _owner()
        convs = await asyncio.gather(*(javis.mainline(o) for _ in range(5)))
        assert len({c["id"] for c in convs}) == 1
        pinned = [c for c in await db_mod.list_conversations(o) if c["pinned"]]
        assert len(pinned) == 1
