"""The desktop in Javis's asynchronous rhythm (javis.md §P3.21).

A live run (2026-11-19, 知乎 QR login) showed the mismatch: the main line
opened the desktop itself, answered "scan it and tell me", and the desktop was
deleted a second later with the turn. Now the main line has no desktop (GUI
work is a task's), a task that waits for the owner tells them, and an event
turn cannot park the main line on a question nobody can answer."""

import asyncio
import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio

from agent import agent_loop as al
from agent.human_requests import HumanRequestBroker
from agent.prompts import get_system_prompt, javis_turn_context
from core import db as db_mod, run_registry
from javis import javis, javis_db, javis_tasks
from tests.test_steer_and_background import _loop


@pytest_asyncio.fixture
async def tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "conversations.db"))
    await db_mod.init_db()


@pytest.fixture(autouse=True)
def _clean():
    run_registry._runs.clear()
    yield
    run_registry._runs.clear()


async def _owner(name="ada"):
    return (await db_mod.create_user(name, "x"))["id"]


class TestBrokerObserver:
    @pytest.mark.asyncio
    async def test_on_change_sees_the_wait_start_and_settle(self):
        b = HumanRequestBroker(available=True)
        seen = []
        b.on_change = seen.append
        t = asyncio.create_task(b.request("desktop", "请扫码登录知乎", timeout=5))
        for _ in range(50):
            if b.pending:
                break
            await asyncio.sleep(0.01)
        b.answer(b.pending["request_id"], "answered")
        assert (await t).status == "answered"
        assert seen[0]["kind"] == "desktop" and seen[0]["prompt"] == "请扫码登录知乎"
        assert seen[-1] is None

    @pytest.mark.asyncio
    async def test_a_failing_observer_never_breaks_the_turn(self):
        b = HumanRequestBroker(available=True)

        def boom(_):
            raise RuntimeError("x")
        b.on_change = boom
        assert (await b.request("question", "q?", timeout=0.05)).status == "timeout"


class TestEventTurnsCannotAsk:
    @pytest.mark.asyncio
    async def test_questions_off_steering_on(self):
        async def gen():
            await asyncio.sleep(10)
            yield ""
        run = run_registry.start_run("c-evt", gen(), human_available=True, ask_available=False)
        try:
            assert run.human.available is False      # dra-ask / ask-human: unavailable at once
            assert run.steer.available is True       # the owner may still type into it
        finally:
            run.task.cancel()
        run2 = run_registry.start_run("c-typed", gen(), human_available=True)
        try:
            assert run2.human.available is True
        finally:
            run2.task.cancel()

    @pytest.mark.asyncio
    async def test_launch_turn_passes_it(self, tmp_db, monkeypatch):
        from routers import research
        o = await _owner()
        main = await javis.mainline(o)
        kw_seen = {}

        def fake_stream(**kw):
            async def gen():
                yield ""
            return gen()
        monkeypatch.setattr(research, "_stream_with_persistence", fake_stream)
        monkeypatch.setattr(run_registry, "start_run", lambda *a, **k: kw_seen.update(k) or "run")
        ev = {"source": "timer", "kind": "reminder", "payload": {"note": "喝水"},
              "created_at": datetime.now(timezone.utc).isoformat(), "id": 1}
        assert await javis.launch_turn(o, main, [ev]) == "run"
        assert kw_seen["ask_available"] is False and kw_seen["human_available"] is True

    @pytest.mark.asyncio
    async def test_turn_context_says_so(self, tmp_db):
        info = await javis.prompt_info(await javis.mainline(await _owner()), unattended=True)
        assert "`dra-ask` returns unavailable at once" in javis_turn_context(info)


class TestMainLineHasNoDesktop:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("cmd,marker,payload", [
        ('dra-desktop open-url "https://www.zhihu.com"', "__DRA_DESKTOP__",
         {"action": "open-url", "url": "https://www.zhihu.com"}),
        ('dra-computer-use zhihu --task "读推荐页"', "__DRA_CU__", {"name": "zhihu", "task": "读推荐页"}),
    ])
    async def test_refused_before_any_desktop_exists(self, monkeypatch, cmd, marker, payload):
        loop = _loop(MagicMock())
        loop._in_mainline = True

        async def dispatch(sbx, c, **kw):
            return {"exit_code": 0, "stdout": "", "stderr": f"{marker} {json.dumps(payload)}"}
        monkeypatch.setattr(al, "dispatch_bash", dispatch)
        desk = AsyncMock()
        monkeypatch.setattr(loop, "_dispatch_desktop", desk)
        out = json.loads(await loop.execute_tool(cmd))
        assert out["exit_code"] == 2 and "no desktop" in out["stderr"] and "dra-task start" in out["stderr"]
        assert marker not in out["stdout"] + out["stderr"]
        desk.assert_not_called()

    @pytest.mark.asyncio
    async def test_other_conversations_keep_it(self, monkeypatch):
        loop = _loop(MagicMock())

        async def dispatch(sbx, c, **kw):
            return {"exit_code": 0, "stdout": "", "stderr": '__DRA_DESKTOP__ {"action": "screenshot"}'}
        monkeypatch.setattr(al, "dispatch_bash", dispatch)
        desk = AsyncMock(return_value=json.dumps({"exit_code": 0, "stdout": "ok", "stderr": ""}))
        monkeypatch.setattr(loop, "_dispatch_desktop", desk)
        await loop.execute_tool("dra-desktop screenshot")
        desk.assert_called_once()

    @pytest.mark.asyncio
    async def test_prepare_marks_the_main_line(self, tmp_db):
        o = await _owner()
        main = await javis.mainline(o)
        other = await db_mod.create_conversation("x", o)
        for conv, expect in ((main, True), (other, False)):
            loop = al.AgentLoop(user_question="q", history=[], conversation_id=conv["id"])
            loop.ctx.initialize_workspace = AsyncMock()
            loop.ctx.reset_todo = AsyncMock()
            loop._install_turn_records = AsyncMock()
            loop._prime_todo_baseline = AsyncMock()
            await loop.prepare()
            assert loop._in_mainline is expect

    @pytest.mark.asyncio
    async def test_prompts(self, tmp_db):
        info = await javis.prompt_info(await javis.mainline(await _owner()))
        main = get_system_prompt(javis=info, human_ask_available=True)
        assert "dra-computer-use NAME" not in main and "## Computer Use" not in main
        assert "You have no desktop; tasks do." in main
        plain = get_system_prompt(human_ask_available=True)
        from core.config import config
        if config.computer_use_enabled:
            assert "dra-computer-use NAME" in plain
        task = get_system_prompt(javis_task={"owner_name": "ada", "title": "知乎", "full_access": True})
        assert "Never end your answer with" in task and "dra-desktop ask-human" in task


class TestTaskWaitsForOwner:
    @pytest.mark.asyncio
    async def test_a_waiting_task_notifies_and_shows_waiting(self, tmp_db, monkeypatch):
        o = await _owner()
        conv = await db_mod.create_conversation("知乎", o)
        task = {"id": "t1", "title": "知乎 AI 资讯", "status": "running", "conversation_id": conv["id"],
                "full_access": True, "created_at": "x"}
        b = HumanRequestBroker(available=True)
        b.on_change = javis_tasks._waiting_observer(o, task, conv["id"])
        run = MagicMock(done=False, human=b)
        monkeypatch.setattr(run_registry, "get_run", lambda cid: run if cid == conv["id"] else None)

        t = asyncio.create_task(b.request("desktop", "请用知乎 App 扫码登录", timeout=5))
        for _ in range(100):
            if b.pending and await _notices(o):
                break
            await asyncio.sleep(0.02)
        assert javis_tasks._view(task)["waiting"] == "请用知乎 App 扫码登录"
        b.answer(b.pending["request_id"], "answered")
        await t
        assert javis_tasks._view(task)["waiting"] is None

        rows = await _notices(o)
        assert len(rows) == 1
        assert rows[0]["conversation_id"] == conv["id"]          # leads to the task, not the main line
        assert "知乎 AI 资讯" in rows[0]["text"] and "扫码" in rows[0]["text"]


class TestWaitingStatus:
    """javis.md §P3.32: the status says what waits, from the live runs."""

    @staticmethod
    def _run(cid, owner, asking="哪个市场？"):
        run = run_registry.Run(cid, owner=owner)
        if asking:
            run.human._pending = {"request_id": "r", "kind": "question", "prompt": asking, "options": (),
                                  "timeout": 60, "default": "", "started_at": 1.0}
        return run

    @pytest.mark.asyncio
    async def test_main_line_and_tasks_only_and_not_after_the_notice_is_read(self, tmp_db, monkeypatch):
        o = await _owner()
        main = await javis.mainline(o)
        chat = await db_mod.create_conversation("独立", o)
        conv = await db_mod.create_conversation("登录", o, javis_task_id="t1")
        quiet = await db_mod.create_conversation("安静", o, javis_task_id="t2")
        closed = self._run("closed", o)
        closed.closed = True
        monkeypatch.setattr(run_registry, "_runs", {
            main["id"]: self._run(main["id"], o), chat["id"]: self._run(chat["id"], o),
            conv["id"]: self._run(conv["id"], o, "扫码"), quiet["id"]: self._run(quiet["id"], o, None),
            "closed": closed, "other": self._run("other", "someone-else")})
        await javis.notify_owner(o, "任务在问你", conv["id"], source="task")
        await javis_db.mark_notifications_read(o, None)
        rows = (await javis.status(o))["summary"]["waiting"]
        assert {(w["conversation_id"], w["task_id"], w["prompt"]) for w in rows} == {
            (main["id"], None, "哪个市场？"), (conv["id"], "t1", "扫码")}

    @pytest.mark.asyncio
    async def test_a_typed_turn_tells_the_open_pages_when_it_starts_and_stops_waiting(self, tmp_db, monkeypatch):
        o = await _owner()
        said = []
        monkeypatch.setattr(javis.user_events, "publish", lambda owner, kind, **kw: said.append((owner, kind)))
        run = self._run("c", o, None)
        javis.watch_waiting(run, o)
        t = asyncio.create_task(run.human.request("question", "哪个市场？", timeout=5))
        for _ in range(100):
            if run.human.pending:
                break
            await asyncio.sleep(0.01)
        assert said == [(o, "javis")]
        run.human.answer(run.human.pending["request_id"], "answered", "中国")
        await t
        assert said == [(o, "javis")] * 2


async def _notices(owner):
    async with db_mod._connect() as d:
        cur = await d.execute("SELECT text, conversation_id FROM javis_notifications WHERE owner = ?", (owner,))
        return [{"text": r[0], "conversation_id": r[1]} for r in await cur.fetchall()]
