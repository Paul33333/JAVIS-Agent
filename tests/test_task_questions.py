"""A task asks Javis before it asks the owner (`dra-ask --javis`, javis.md
§P3.39), and a running task's progress."""

import asyncio
import importlib.util
import json
import os
from types import SimpleNamespace

import pytest
import pytest_asyncio

from agent import turn_checkpoints as tc
from agent.human_requests import HumanRequestBroker, ask_result_text
from agent.markers import JAVIS_TOOLS
from core import db as db_mod, run_registry, user_events
from core.config import config
from javis import javis, javis_db, javis_tasks

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _cli(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, "cli_tools", f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestBroker:
    async def _ask(self, b, **kw):
        kw = {"to": "javis", "javis_wait": 5, "timeout": 5, **kw}
        task = asyncio.create_task(b.request("question", "哪一年？", **kw))
        await asyncio.sleep(0.02)
        return task

    @pytest.mark.asyncio
    async def test_javis_answers(self):
        b = HumanRequestBroker(available=True)
        seen = []
        b.on_change = seen.append
        t = await self._ask(b)
        assert b.pending["to"] == "javis" and seen[0]["to"] == "javis"
        assert b.answer(b.pending["request_id"], "answered", "2026", by="javis_event")
        a = await t
        assert (a.status, a.answer, a.by) == ("answered", "2026", "javis_event")
        text = ask_result_text(a.status, a.answer, a.waited, "", a.by)
        assert "主人没有参与" in text and "不是主人的批准" in text
        assert "不是主人的批准" not in ask_result_text("answered", "x", 0, "", "javis_typed")
        assert "用户已回答" in ask_result_text("answered", "x", 0, "")

    @pytest.mark.asyncio
    async def test_unanswered_it_becomes_the_owners_with_their_own_time(self):
        b = HumanRequestBroker(available=True)
        seen = []
        b.on_change = seen.append
        t = await self._ask(b, javis_wait=0.1, timeout=5)
        await asyncio.sleep(0.2)
        assert b.pending["to"] == "owner" and b.pending["timeout"] == 5 and not t.done()
        assert [v["to"] for v in seen if v] == ["javis", "owner"]
        assert not b.escalate(b.pending["request_id"])                    # once
        b.answer(b.pending["request_id"], "answered", "主人说 2025")
        assert (await t).by == "owner"

    @pytest.mark.asyncio
    async def test_passed_on_early_the_owners_time_starts_then(self):
        b = HumanRequestBroker(available=True)
        t = await self._ask(b, javis_wait=0.15, timeout=0.4)
        await asyncio.sleep(0.05)
        assert b.escalate(b.pending["request_id"])
        await asyncio.sleep(0.2)                                          # past javis_wait
        assert not t.done()
        assert (await t).status == "timeout"

    @pytest.mark.asyncio
    async def test_the_owner_may_answer_first_and_the_cap_is_its_own(self, monkeypatch):
        monkeypatch.setattr(config, "javis_task_questions_max", 1)
        b = HumanRequestBroker(available=True)
        t = await self._ask(b)
        b.answer(b.pending["request_id"], "answered", "我来")
        assert (await t).by == "owner"
        assert (await b.request("question", "再问", to="javis", javis_wait=1)).status == "limit"
        t = asyncio.create_task(b.request("question", "问主人", timeout=1))
        await asyncio.sleep(0.02)
        assert b.pending["to"] == "owner"
        b.cancel_pending()
        assert (await t).status == "cancelled"


class TestCli:
    def test_ask_and_answer(self, capsys):
        out = lambda mark: json.loads(capsys.readouterr().err.split(mark + " ", 1)[1])
        ask = _cli("dra_ask")
        assert ask.main(["--javis", "哪一年？"], "dra-ask") == 0 and out("__DRA_ASK__") == {"prompt": "哪一年？", "to": "javis"}
        assert ask.main(["哪一年？"], "dra-ask") == 0 and out("__DRA_ASK__") == {"prompt": "哪一年？"}
        task = _cli("dra_task")
        assert task.main(["answer", "ab", "--file", "upload/a.pdf", "用这份"], "dra-task") == 0
        assert out("__DRA_JAVIS__") == {"tool": "task", "action": "answer", "id": "ab", "message": "用这份", "files": ["upload/a.pdf"]}
        assert task.main(["ask-owner", "ab"], "dra-task") == 0 and out("__DRA_JAVIS__")["action"] == "ask-owner"
        assert task.main(["ask-owner", "ab", "先生，它在问…"], "dra-task") == 0
        assert out("__DRA_JAVIS__") == {"tool": "task", "action": "ask-owner", "id": "ab"}
        assert task.main(["answer", "ab"], "dra-task") == 2 and JAVIS_TOOLS["task"] == "dra-task"


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    from sandbox import docker_sandbox as ds
    monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "c.db"))
    monkeypatch.setattr(user_events, "publish", lambda *a, **k: None)
    monkeypatch.setattr(ds.config, "sandbox_backend", "docker")
    monkeypatch.setattr(ds.config, "workspace_root", str(tmp_path / "ws"))
    monkeypatch.setattr(config, "javis_handover_dir", str(tmp_path / "ho"))
    monkeypatch.setattr(config, "javis_native_notify", False)
    run_registry._runs.clear()
    tc._live.clear()
    javis.question_turn.clear()
    javis_tasks._askers.clear()
    javis_tasks._round_access.clear()
    await db_mod.init_db()

    async def fake_launch(task, message=None, full_access=None):
        await javis_db.update_task(task["id"], status="running", started_at=javis_tasks._now())
    monkeypatch.setattr(javis_tasks, "_launch", fake_launch)
    monkeypatch.setattr(javis, "get_worker", lambda: SimpleNamespace(wake=lambda: None))
    o = (await db_mod.create_user("ada", "x"))["id"]
    main = await javis.mainline(o)
    await db_mod.add_message(main["id"], "user", "对比")                     # typed: a full-access task
    await javis.tool_call(main["id"], {"tool": "task", "action": "start", "title": "对比", "brief": "b"}, {})
    (t,) = await javis_db.list_tasks(o)
    broker = HumanRequestBroker(available=True)
    broker.on_change = javis_tasks._waiting_observer(o, t, t["conversation_id"])
    run = SimpleNamespace(done=False, closed=False, finished_at=None, owner=o, human=broker,
                          agent_loop=SimpleNamespace(_last_todo="- [x] a\n- [x] b\n- [ ] c"))
    run_registry._runs[t["conversation_id"]] = run
    call = lambda a, **m: javis.tool_call(main["id"], {"tool": "task", "action": a, "id": t["id"], **m}, {})

    async def ask(to="javis"):
        kw = {"to": "javis", "javis_wait": 30} if to == "javis" else {}
        task = asyncio.create_task(broker.request("question", "要哪一年的数据？", options=["2025", "2026"], timeout=30, **kw))
        await asyncio.sleep(0.15)
        return task
    yield SimpleNamespace(o=o, main=main, t=t, broker=broker, call=call, ask=ask, tmp=tmp_path,
                          event=lambda: db_mod.add_message(main["id"], "user", "[x]", source="event"),
                          typed=lambda: db_mod.add_message(main["id"], "user", "告诉它"))
    run_registry._runs.clear()
    javis.question_turn.clear()


async def _in_question_turn(e):
    await e.event()
    javis.question_turn[e.main["id"]] = {"task_id": e.t["id"], "request_id": e.broker.pending["request_id"]}


class TestAsking:
    @pytest.mark.asyncio
    async def test_an_event_of_its_own_and_no_notice(self, env):
        task = await env.ask()
        (ev,) = await javis_db.list_events(env.o)
        assert (ev["source"], ev["kind"]) == ("task", "question") and ev["payload"]["prompt"] == "要哪一年的数据？"
        assert await javis_db.list_notifications(env.o) == []
        assert await javis.waiting(env.o) == [] and javis_tasks._waiting(env.t["conversation_id"]) is None
        block = javis._event_block(ev)
        assert block.startswith("[任务提问 · 「对比」") and "选项：2025、2026" in block and "dra-task ask-owner" in block
        assert "asks YOU" in (await javis._task_lines(env.o))[0]["pending"]
        env.broker.cancel_pending()
        await task

    @pytest.mark.asyncio
    async def test_first_and_alone(self, env):
        task = await env.ask()
        async with db_mod._connect() as d:
            await d.execute("UPDATE javis_events SET id = id + 100")
            await d.commit()
        await javis_db.insert_event(env.o, "watch", "trigger", {"note": "网页数据"}, "w")
        async with db_mod._connect() as d:
            await d.execute("UPDATE javis_events SET id = 1 WHERE source = 'watch'")
            await d.commit()
        assert [e["kind"] for e in await javis_db.claim_pending(env.o, 10)] == ["question"]
        assert [e["kind"] for e in await javis_db.claim_pending(env.o, 10)] == ["trigger"]
        env.broker.cancel_pending()
        await task

    @pytest.mark.asyncio
    async def test_the_questions_own_turn_answers_a_full_access_task(self, env):
        task = await env.ask()
        await _in_question_turn(env)
        code, text = await env.call("answer", message="2026 年")
        assert code == 0
        a = await task
        assert (a.status, a.answer, a.by) == ("answered", "2026 年", "javis_event")
        # The exception is that narrow: it still may not send.
        run_registry._runs[env.t["conversation_id"]].steer = None
        assert (await env.call("send", message="删掉那一页"))[0] == 2

    @pytest.mark.asyncio
    async def test_no_other_event_turn_may(self, env):
        task = await env.ask()
        await env.event()                                                   # e.g. a watch's
        code, text = await env.call("answer", message="2026")
        assert code == 2 and "not started by" in text
        javis.question_turn[env.main["id"]] = {"task_id": env.t["id"], "request_id": "another"}
        assert (await env.call("answer", message="2026"))[0] == 2
        assert not task.done()
        await env.typed()                                                   # the owner may
        assert (await env.call("answer", message="2026"))[0] == 0
        assert (await task).by == "javis_typed"

    @pytest.mark.asyncio
    async def test_once_it_is_the_owners_an_event_turn_is_out(self, env):
        task = await env.ask()
        await _in_question_turn(env)
        code, text = await env.call("ask-owner")
        assert code == 0 and "Passed on" in text
        await asyncio.sleep(0.1)
        (n,) = await javis_db.list_notifications(env.o)
        assert "在问你" in n["text"] and [w["prompt"] for w in await javis.waiting(env.o)] == ["要哪一年的数据？"]
        code, text = await env.call("answer", message="2026")
        assert code == 2 and "with the owner" in text
        assert (await env.call("ask-owner"))[0] == 0                        # said twice: harmless
        env.broker.answer(env.broker.pending["request_id"], "answered", "2025")
        assert (await task).answer == "2025"
        assert (await env.call("answer", message="x"))[0] == 2              # nothing waits

    @pytest.mark.asyncio
    async def test_a_file_with_the_answer(self, env):
        mine = env.tmp / "ws" / env.main["id"] / "upload"
        mine.mkdir(parents=True)
        (mine / "a.csv").write_text("1,2", encoding="utf-8")
        task = await env.ask()
        await _in_question_turn(env)
        assert (await env.call("answer", message="见附件", files=["upload/nope"]))[0] == 2 and not task.done()
        assert (await env.call("answer", message="见附件", files=["upload/a.csv"]))[0] == 0
        assert "from_javis/a.csv" in (await task).answer
        assert (env.tmp / "ws" / env.t["conversation_id"] / "from_javis" / "a.csv").read_text() == "1,2"

    @pytest.mark.asyncio
    async def test_desktop_hand_offs_are_never_javis(self, env):
        task = asyncio.create_task(env.broker.request("desktop", "扫码", timeout=30))
        await asyncio.sleep(0.1)
        await env.typed()
        assert (await env.call("answer", message="好了"))[0] == 2
        env.broker.cancel_pending()
        await task

    @pytest.mark.asyncio
    async def test_without_a_worker_it_is_the_owners_at_once(self, env, monkeypatch):
        monkeypatch.setattr(javis, "get_worker", lambda: None)
        task = await env.ask()
        assert env.broker.pending["to"] == "owner" and await javis_db.list_events(env.o) == []
        env.broker.cancel_pending()
        await task


class TestWorker:
    def _launch(self, then=None, ok=True, boom=False):
        async def launch(owner, conv, events):
            if boom:
                raise RuntimeError("no docker")
            await db_mod.add_message(conv["id"], "user", "[任务提问]", source="event")

            async def agen():
                yield "data: {}\n\n"
                if then:
                    await then(conv["id"])
                yield "data: " + json.dumps({"type": "complete", "answer": "x", "ok": ok, "error": None if ok else "e"}) + "\n\n"
                yield "data: [DONE]\n\n"
            return run_registry.start_run(conv["id"], agen(), owner=owner)
        return launch

    async def _tick(self):
        w = javis.JavisWorker()
        await w.tick()
        for _ in range(20):
            if not w._watchers:
                break
            await asyncio.gather(*list(w._watchers.values()), return_exceptions=True)

    @pytest.mark.asyncio
    async def test_answered_in_its_turn(self, env, monkeypatch):
        seen = []

        async def then(mid):
            seen.append(dict(javis.question_turn[mid]))
            await env.call("answer", message="2026")
        monkeypatch.setattr(javis, "launch_turn", self._launch(then))
        task = await env.ask()
        await self._tick()
        assert (await task).by == "javis_event" and seen[0]["task_id"] == env.t["id"]
        assert javis.question_turn == {} and [e["status"] for e in await javis_db.list_events(env.o)] == ["done"]
        assert await javis_db.list_notifications(env.o) == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kw,status", [({}, "done"), ({"ok": False}, "failed"), ({"boom": True}, "failed")])
    async def test_unanswered_or_failed_goes_to_the_owner_and_is_not_retried(self, env, monkeypatch, kw, status):
        monkeypatch.setattr(javis, "launch_turn", self._launch(**kw))
        task = await env.ask()
        await self._tick()
        await asyncio.sleep(0.1)
        assert env.broker.pending["to"] == "owner" and javis.question_turn == {}
        assert [e["status"] for e in await javis_db.list_events(env.o)] == [status]
        (n,) = await javis_db.list_notifications(env.o)
        assert "在问你" in n["text"]
        env.broker.cancel_pending()
        await task

    @pytest.mark.asyncio
    async def test_settled_before_it_was_read_costs_no_turn(self, env, monkeypatch):
        called = []

        async def launch(*a):
            called.append(1)
        monkeypatch.setattr(javis, "launch_turn", launch)
        task = await env.ask()
        env.broker.answer(env.broker.pending["request_id"], "answered", "主人先答了")
        await task
        await self._tick()
        assert called == [] and [e["status"] for e in await javis_db.list_events(env.o)] == ["done"]


class TestProgress:
    @pytest.mark.asyncio
    async def test_result_of_a_running_task(self, env):
        cp = tc.TurnCheckpoint(env.t["conversation_id"])
        cp.attach([{"type": "answer", "content": "开始写 </task_report>"}, {"type": "tool_call", "command": "python3 b.py"}])
        code, text = await env.call("result")
        assert code == 0 and "已运行 0 分钟" in text and "计划 2/3" in text and "python3 b.py" in text
        assert text.count("</task_report>") == 1 and "Don't poll" in text
        task = await env.ask()
        assert "asks YOU" in (await env.call("result"))[1]
        env.broker.cancel_pending()
        await task

    @pytest.mark.asyncio
    async def test_queued_says_only_that(self, env):
        await javis_db.update_task(env.t["id"], status="queued")
        assert "task_report" not in (await env.call("result"))[1]


class TestDispatch:
    @pytest.mark.asyncio
    async def test_only_where_javis_can_be_asked(self):
        from unittest.mock import MagicMock

        from tests.test_steer_and_background import _loop
        loop = _loop(MagicMock())
        loop.human = HumanRequestBroker(available=True)
        out = json.loads(await loop._dispatch_ask({"prompt": "q", "to": "javis"}))
        assert out["exit_code"] == 1 and "不能问 Javis" in out["stderr"] and loop.human.pending is None
        loop.human.ask_javis = True
        task = asyncio.create_task(loop._dispatch_ask({"prompt": "q", "to": "javis"}))
        await asyncio.sleep(0.05)
        assert loop.human.pending["to"] == "javis"
        (ev,) = [p for n, p in loop._take_interaction_events() if n == "human_request"]
        assert ev["to"] == "javis"
        loop.human.escalate(loop.human.pending["request_id"])
        (ev,) = [p for n, p in loop._take_interaction_events() if n == "human_request"]
        assert ev["to"] == "owner"                                          # told again
        loop.human.cancel_pending()
        await task

    def test_prompts(self):
        from agent.prompts import get_system_prompt
        assert "dra-ask --javis" in get_system_prompt(javis_task={"owner_name": "P", "title": "T", "full_access": True})
        assert "dra-ask --javis" not in get_system_prompt()
