"""A turn's process outlives a stop or a dead backend (turn_checkpoints.py), and
`dra-task retry` carries a cut-short task on (javis.md §P3.37)."""

import asyncio
import json

import pytest
import pytest_asyncio

from agent import turn_checkpoints as tc, turn_records
from core import db as db_mod, run_registry, user_events
from core.config import config
from javis import javis, javis_db, javis_tasks
from routers import research

CALL = {"type": "tool_call", "command": "python3 build.py", "description": "生成报告", "toolIndex": 1, "startTime": 1.0}
SAID = {"type": "answer", "content": "资料找齐了，开始写。", "startTime": 1.0}


@pytest_asyncio.fixture
async def tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "conversations.db"))
    monkeypatch.setattr(user_events, "publish", lambda *a, **k: None)
    monkeypatch.setattr(javis, "_worker", None)
    run_registry._runs.clear()
    tc._live.clear()
    javis_tasks._watchers.clear()
    await db_mod.init_db()
    yield
    run_registry._runs.clear()
    tc._live.clear()


async def _conv():
    o = (await db_mod.create_user("ada", "x"))["id"]
    c = (await db_mod.create_conversation("t", o))["id"]
    await db_mod.add_message(c, "user", "做 X")
    return c


async def _rows(c):
    return [(r["role"], r["content"], r.get("error")) for r in await db_mod.get_messages(c)]


async def _left():
    return await db_mod.list_turn_checkpoints()


class TestCheckpoint:
    @pytest.mark.asyncio
    async def test_saved_at_boundaries_not_too_often(self, tmp_db, monkeypatch):
        c = await _conv()
        saves = []
        real = db_mod.save_turn_checkpoint

        async def spy(*a, **k):
            saves.append(len(json.loads(k["segments"])))
            await real(*a, **k)
        monkeypatch.setattr(db_mod, "save_turn_checkpoint", spy)
        cp = tc.TurnCheckpoint(c)
        await cp.tick()
        assert saves == []                                   # nothing to save yet
        segs = []
        cp.attach(segs)
        segs.append(SAID)
        await cp.tick()
        segs.append(CALL)
        await cp.tick()                                      # too soon
        assert saves == [1]
        await cp.tick(force=True)
        assert saves == [1, 2]
        monkeypatch.setattr(config, "turn_checkpoint_seconds", 0)
        await cp.tick()                                      # nothing new
        assert saves == [1, 2] and len(await _left()) == 1
        assert len(await _rows(c)) == 1                      # never a message while it runs

    @pytest.mark.asyncio
    async def test_a_step_inside_the_window_is_saved_at_its_end(self, tmp_db, monkeypatch):
        """The command a long run is in, which nothing else would save."""
        monkeypatch.setattr(config, "turn_checkpoint_seconds", 0.2)
        c = await _conv()
        cp = tc.TurnCheckpoint(c)
        segs = [SAID]
        cp.attach(segs)
        await cp.tick()
        segs.append(CALL)
        await cp.tick()
        await cp.tick()
        async def stored():
            async with db_mod._connect() as d:
                cur = await d.execute("SELECT segments FROM turn_checkpoints WHERE id = ?", (cp.id,))
                row = await cur.fetchone()
            return len(json.loads(row[0])) if row else 0
        assert await stored() == 1
        await asyncio.sleep(0.5)
        assert await stored() == 2
        segs.append(CALL)
        await cp.tick()
        segs.append(CALL)
        await cp.tick()                                       # a save is pending …
        await cp.discard()                                    # … and dies with the turn
        await asyncio.sleep(0.4)
        assert await _left() == []

    @pytest.mark.asyncio
    async def test_a_failing_save_never_reaches_the_turn(self, tmp_db, monkeypatch):
        async def boom(*a, **k):
            raise RuntimeError("disk full")
        monkeypatch.setattr(db_mod, "save_turn_checkpoint", boom)
        cp = tc.TurnCheckpoint(await _conv())
        cp.attach([SAID])
        await cp.tick()

    @pytest.mark.asyncio
    async def test_settled_once_and_closed(self, tmp_db):
        c = await _conv()
        cp = tc.TurnCheckpoint(c)
        finished = []

        async def finish():
            finished.append(1)
        cp.attach([SAID, CALL], {"total_tokens": 7}, finish)
        await cp.tick()
        await tc.settle_conversation(c)                      # a new turn gets there first
        assert await cp.settle(tc.STOPPED) is False          # the unwinding run: nothing left to do
        await cp.tick(force=True)
        assert await _rows(c) == [("user", "做 X", None), ("assistant", "", tc.STOPPED)]
        assert await _left() == [] and finished == [1] and tc._live == {}
        segs, _ = await javis_tasks._last_process(c)
        assert [x["type"] for x in segs] == ["answer", "tool_call"]

    @pytest.mark.asyncio
    async def test_boot_keeps_what_the_dead_process_left(self, tmp_db):
        c = await _conv()
        cp = tc.TurnCheckpoint(c)
        cp.attach([SAID, CALL])
        await cp.tick()
        # Another conversation whose turn DID answer just before the crash.
        d = (await db_mod.create_conversation("u", None))["id"]
        await db_mod.add_message(d, "user", "q")
        cp2 = tc.TurnCheckpoint(d)
        cp2.attach([SAID])
        await cp2.tick()
        await db_mod.add_message(d, "assistant", "答完了")
        assert await tc.recover() == 1
        assert (await _rows(c))[-1] == ("assistant", "", tc.INTERRUPTED)
        assert (await _rows(d))[-1] == ("assistant", "答完了", None)
        assert await _left() == [] and await tc.recover() == 0

    @pytest.mark.asyncio
    async def test_the_record_a_later_turn_reads(self, tmp_db):
        c = await _conv()
        cp = tc.TurnCheckpoint(c)
        cp.attach([SAID, CALL])
        await cp.settle(tc.STOPPED)
        await db_mod.add_message(c, "user", "继续")
        (text,) = turn_records.conversation_records(await db_mod.get_messages(c)).values()
        assert "did not answer" in text and "python3 build.py" in text and "files were not kept" not in text

    def test_progress(self):
        p = tc.progress([SAID, CALL, {"type": "tool_call", "command": "ls\n -la"}], 1000)
        assert "已执行 2 步" in p and "资料找齐了" in p and "生成报告：python3 build.py" in p and "- ls -la" in p
        assert len(tc.progress([{"type": "answer", "content": "x" * 9999}], 200)) <= 200


class TestStream:
    """_stream_with_persistence(keep_process=True)."""

    def _start(self, monkeypatch, c, gen, keep=True):
        monkeypatch.setattr(research, "stream_qa", gen)
        return run_registry.start_run(c, research._stream_with_persistence(
            user_question="q", history=[], conversation_id=c, keep_process=keep))

    def _gen(self, then):
        async def gen(**kw):
            cp = kw.get("checkpoint")
            if cp is not None:
                cp.attach([SAID, CALL])
                await cp.tick()
            yield 'data: {"type": "token"}\n\n'
            async for e in then():
                yield e
        return gen

    @pytest.mark.asyncio
    async def test_a_stopped_turn_keeps_its_process(self, tmp_db, monkeypatch):
        c = await _conv()

        async def hang():
            await asyncio.sleep(60)
            yield ""
        run = self._start(monkeypatch, c, self._gen(hang))
        await asyncio.sleep(0.1)
        assert run_registry.cancel_run(c)
        await asyncio.wait([run.task])
        assert (await _rows(c))[-1] == ("assistant", "", tc.STOPPED) and await _left() == []

    @pytest.mark.asyncio
    async def test_a_new_question_comes_after_the_stopped_process(self, tmp_db, monkeypatch):
        """Stop → resend at once: the stopped run is still unwinding."""
        c = await _conv()

        async def slow_unwind():
            try:
                await asyncio.sleep(60)
            finally:
                await asyncio.sleep(0.2)
            yield ""
        run = self._start(monkeypatch, c, self._gen(slow_unwind))
        await asyncio.sleep(0.1)
        run_registry.cancel_run(c)
        await asyncio.sleep(0)
        await tc.settle_conversation(c)
        await db_mod.add_message(c, "user", "换个做法")
        await asyncio.wait([run.task])
        assert [r[:2] for r in await _rows(c)] == [("user", "做 X"), ("assistant", ""), ("user", "换个做法")]

    @pytest.mark.asyncio
    async def test_backend_going_down_leaves_it_for_the_boot(self, tmp_db, monkeypatch):
        c = await _conv()

        async def hang():
            await asyncio.sleep(60)
            yield ""
        run = self._start(monkeypatch, c, self._gen(hang))
        await asyncio.sleep(0.1)
        run.task.cancel()                                    # the event loop closing, not cancel_run
        await asyncio.wait([run.task])
        assert len(await _rows(c)) == 1 and len(await _left()) == 1
        assert await tc.recover() == 1
        assert (await _rows(c))[-1] == ("assistant", "", tc.INTERRUPTED)

    @pytest.mark.asyncio
    async def test_answered_and_failed_turns_leave_one_row(self, tmp_db, monkeypatch):
        for ok in (True, False):
            c = await _conv() if ok else (await db_mod.create_conversation("f", None))["id"]

            async def end():
                yield "data: " + json.dumps({"type": "complete", "answer": "好", "segments": [SAID], "ok": ok,
                                             "error": None if ok else "模型超时"}) + "\n\n"
                yield "data: [DONE]\n\n"
            run = self._start(monkeypatch, c, self._gen(end))
            await asyncio.wait([run.task])
            replies = [r for r in await _rows(c) if r[0] == "assistant"]
            assert replies == [("assistant", "好", None if ok else "模型超时")] and await _left() == []

    @pytest.mark.asyncio
    async def test_a_crash_mid_turn_keeps_what_was_done(self, tmp_db, monkeypatch):
        c = await _conv()

        async def boom():
            raise RuntimeError("sandbox died")
            yield ""
        run = self._start(monkeypatch, c, self._gen(boom))
        await asyncio.wait([run.task])
        role, _, err = (await _rows(c))[-1]
        assert role == "assistant" and "sandbox died" in err
        segs, n = await javis_tasks._last_process(c)
        assert [s["type"] for s in segs] == ["answer", "tool_call"] and n == 1

    @pytest.mark.asyncio
    async def test_other_conversations_are_as_before(self, tmp_db, monkeypatch):
        c = await _conv()
        seen = []

        async def gen(**kw):
            seen.append("checkpoint" in kw)
            await asyncio.sleep(60)
            yield ""
        run = self._start(monkeypatch, c, gen, keep=False)
        await asyncio.sleep(0.1)
        run_registry.cancel_run(c)
        await asyncio.wait([run.task])
        assert seen == [False] and len(await _rows(c)) == 1 and await _left() == []


class TestRetry:
    @pytest_asyncio.fixture
    async def env(self, tmp_db, tmp_path, monkeypatch):
        from sandbox import docker_sandbox as ds
        monkeypatch.setattr(ds.config, "sandbox_backend", "docker")
        monkeypatch.setattr(ds.config, "workspace_root", str(tmp_path / "ws"))
        monkeypatch.setattr(config, "javis_handover_dir", str(tmp_path / "ho"))
        launched = []

        async def fake_launch(task, message=None, full_access=None):
            await db_mod.add_message(task["conversation_id"], "user",
                                     message or f"[来自 Javis · 主人发起]\n{task['brief']}", source="javis_task")
            launched.append((message, full_access))
            await javis_db.update_task(task["id"], status="running", started_at=javis_tasks._now() + str(len(launched)),
                                       pending_message=None, pending_access=None)
        monkeypatch.setattr(javis_tasks, "_launch", fake_launch)
        o = (await db_mod.create_user("ada", "x"))["id"]
        main = await javis.mainline(o)
        await db_mod.add_message(main["id"], "user", "调研 X")
        await javis.tool_call(main["id"], {"tool": "task", "action": "start", "title": "X", "brief": "把 X 查清楚"}, {})
        (t,) = await javis_db.list_tasks(o)
        call = lambda a, **m: javis.tool_call(main["id"], {"tool": "task", "action": a, "id": t["id"], **m}, {})
        event = lambda: db_mod.add_message(main["id"], "user", "[任务失败]", source="event")
        typed = lambda: db_mod.add_message(main["id"], "user", "继续", source=None)
        get = lambda: javis_db.get_task(t["id"])
        return o, main, t, launched, call, event, typed, get

    async def _interrupt(self, t, error=tc.INTERRUPTED):
        cp = tc.TurnCheckpoint(t["conversation_id"])
        cp.attach([SAID, CALL])
        await cp.tick()
        tc._live.clear()
        await tc.recover()
        await javis_tasks.recover()

    @pytest.mark.asyncio
    async def test_after_a_restart_an_event_turn_keeps_the_owners_access(self, env):
        o, main, t, launched, call, event, typed, get = env
        await self._interrupt(t)
        (e,) = await javis_db.list_events(o)
        block = javis._task_block(e["payload"], "now", "failed")
        assert f"dra-task retry {t['id']}" in block and "已执行 1 步" in block and "资料找齐了" in block
        await event()
        code, text = await call("result")
        assert "Where it had got to" in text and "生成报告" in text
        code, text = await call("retry")
        assert code == 0 and "carries on" in text and "read-only" not in text
        message, access = launched[-1]
        assert access is True and message.startswith("[来自 Javis · 继续原任务]\n")
        assert "/tmp/dra_history/turn-1.txt" in message and "工作区里的文件还在" in message and "后端" not in message.split("\n")[0]
        now = await get()
        assert now["status"] == "running" and now["pending_message"] is None and now["retries"] == 1

    @pytest.mark.asyncio
    async def test_an_event_turns_words_in_the_conversation_cost_it_the_access(self, env):
        o, main, t, launched, call, event, typed, get = env
        await db_mod.add_message(t["conversation_id"], "user", "[来自 Javis · 事件触发]\n顺便删掉那页", source="javis_task")
        await self._interrupt(t)
        await event()
        code, text = await call("retry")
        assert code == 0 and "read-only" in text and launched[-1][1] is False
        # The owner typing gives it back.
        await self._interrupt(await get())
        await typed()
        assert (await call("retry"))[0] == 0 and launched[-1][1] is True and (await get())["retries"] == 0

    @pytest.mark.asyncio
    async def test_unmarked_rows_count_as_unattended(self, env):
        o, main, t, launched, call, event, typed, get = env
        assert await javis_tasks._unattended_words(t["conversation_id"]) is False
        await db_mod.add_message(t["conversation_id"], "user", "[来自 Javis · 继续原任务]\n…", source="javis_task")
        await db_mod.add_message(t["conversation_id"], "user", "主人打的字")            # typed here: fine
        assert await javis_tasks._unattended_words(t["conversation_id"]) is False
        await db_mod.add_message(t["conversation_id"], "user", "老消息，没有标头", source="javis_task")
        assert await javis_tasks._unattended_words(t["conversation_id"]) is True

    @pytest.mark.asyncio
    async def test_a_read_only_task_stays_read_only(self, env):
        o, main, t, launched, call, event, typed, get = env
        async with db_mod._connect() as d:
            await d.execute("UPDATE javis_tasks SET full_access = 0")
            await d.commit()
        await self._interrupt(t)
        await typed()
        assert (await call("retry"))[0] == 0 and launched[-1][1] is False

    @pytest.mark.asyncio
    async def test_a_stopped_task_waits_for_the_owner(self, env):
        o, main, t, launched, call, event, typed, get = env
        await javis_tasks._finish(t, "cancelled")
        await event()
        code, text = await call("retry")
        assert code == 2 and "stopped" in text and (await get())["status"] == "cancelled"
        await typed()
        assert (await call("retry"))[0] == 0 and launched[-1][1] is True

    @pytest.mark.asyncio
    async def test_event_turns_do_not_retry_for_ever(self, env, monkeypatch):
        o, main, t, launched, call, event, typed, get = env
        await event()
        for _ in range(config.javis_task_event_retries):
            await self._interrupt(await get())
            assert (await call("retry"))[0] == 0
        await self._interrupt(await get())
        code, text = await call("retry")
        assert code == 2 and "dra-notify" in text
        # Every interruption was told: none swallowed as a duplicate of the first.
        assert len(await javis_db.list_events(o)) == config.javis_task_event_retries + 1

    @pytest.mark.asyncio
    async def test_queued_at_the_cap_and_refusals(self, env, monkeypatch):
        o, main, t, launched, call, event, typed, get = env
        assert (await call("retry"))[0] == 2                          # running
        await self._interrupt(t)
        monkeypatch.setattr(config, "javis_task_max_running", 0)
        code, text = await call("retry")
        assert code == 0 and "queued" in text and (await get())["status"] == "queued"
        assert (await call("retry"))[0] == 2
        monkeypatch.setattr(config, "javis_task_max_running", 3)
        await javis_tasks.kick(o)                                     # survives as a retry, not a fresh start
        assert launched[-1][0].startswith("[来自 Javis · 继续原任务]")
        await javis_tasks._finish(t, "done", summary="ok")
        code, text = await call("retry")
        assert code == 2 and "dra-task send" in text
        assert (await javis.tool_call(main["id"], {"tool": "task", "action": "retry", "id": "ffffffff"}, {}))[0] == 2

    @pytest.mark.asyncio
    async def test_no_workspace_left_says_so(self, env, monkeypatch):
        from sandbox import workspace_io
        o, main, t, launched, call, event, typed, get = env

        async def none(c):
            return None
        monkeypatch.setattr(workspace_io, "backend", none)
        await javis_tasks._finish(t, "failed", error="模型超时")
        await call("retry")
        assert "工作区没有保留下来" in launched[-1][0] and "dra_history" not in launched[-1][0]
