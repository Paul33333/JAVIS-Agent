"""Javis tasks (dra-task, javis_tasks.py; docs/architecture/javis.md §P3):
long work leaves the main line for a linked ordinary conversation whose end
comes back as a `task` event."""

import asyncio
import importlib.util
import json
import os
from unittest.mock import MagicMock

import pytest
import pytest_asyncio
from fastapi import HTTPException

from agent import agent_loop as al
from agent.markers import JAVIS_TOOLS
from agent.prompts import get_system_prompt, javis_turn_context
from core import db as db_mod, run_registry, user_events
from core.config import config
from javis import javis, javis_db, javis_tasks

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
    javis_tasks._watchers.clear()
    javis_tasks._cancelled_by_agent.clear()
    monkeypatch.setattr(javis, "_worker", None)
    monkeypatch.setattr(user_events, "publish", lambda *a, **k: None)
    yield
    run_registry._runs.clear()


async def _owner(name="ada"):
    return (await db_mod.create_user(name, "x"))["id"]


def _load_cli():
    spec = importlib.util.spec_from_file_location("dra_task", os.path.join(ROOT, "cli_tools", "dra_task.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeRun:
    """What _watch reads from a run: its SSE events and its task."""
    def __init__(self, events, cancelled=False):
        self.events = events
        loop = asyncio.get_running_loop()
        self.task = loop.create_future()
        if cancelled:
            self.task.cancel()
        else:
            self.task.set_result(None)


def _complete(answer="结论：A 比 B 好。\n\n细节……", ok=True, files=None):
    return "data: " + json.dumps({"type": "complete", "ok": ok, "answer": answer,
                                  "files_url": files or {}}, ensure_ascii=False) + "\n\n"


def _fake_launch(started):
    async def launch(task):
        started.append(task["id"])
        await javis_db.update_task(task["id"], status="running", started_at=javis_tasks._now())
    return launch


async def _start(conv_id, title="调研 X", brief="把 X 调研清楚，给结论。", **extra):
    return await javis.tool_call(conv_id, {"tool": "task", "action": "start", "title": title,
                                           "brief": brief, **extra}, {})


class TestCli:
    def test_parse(self, capsys, tmp_path):
        cli = _load_cli()
        assert cli.main(["start", "--title", "调研", "把", "X", "查清楚"], "dra-task") == 0
        payload = json.loads(capsys.readouterr().err.split("__DRA_JAVIS__ ", 1)[1])
        assert payload == {"tool": "task", "action": "start", "title": "调研", "brief": "把 X 查清楚"}
        brief = tmp_path / "b.md"
        brief.write_text("长说明\n第二行", encoding="utf-8")
        assert cli.main(["start", "--title", "t", "--project", "旅行", "--brief-file", str(brief)], "dra-task") == 0
        payload = json.loads(capsys.readouterr().err.split("__DRA_JAVIS__ ", 1)[1])
        assert payload["brief"] == "长说明\n第二行" and payload["project"] == "旅行"
        assert cli.main(["start", "brief only"], "dra-task") == 2                     # no title
        assert cli.main(["start", "--title", "t"], "dra-task") == 2                    # no brief
        assert cli.main(["start", "--title", "t", "--brief-file", str(brief), "x"], "dra-task") == 2
        assert cli.main(["start", "--title", "t", "x" * (cli.MAX_BRIEF + 1)], "dra-task") == 2
        assert cli.main(["list"], "dra-task") == 0
        assert cli.main(["result", "abc"], "dra-task") == 0 and cli.main(["cancel"], "dra-task") == 2
        assert cli.main(["frobnicate"], "dra-task") == 2
        os.environ["DRA_IN_SUBAGENT"] = "1"
        try:
            assert cli.main(["list"], "dra-task") == 2
        finally:
            del os.environ["DRA_IN_SUBAGENT"]

    def test_caps_mirror_config(self):
        cli = _load_cli()
        assert cli.MAX_BRIEF == config.javis_task_brief_max_chars
        assert cli.MAX_TITLE == config.javis_task_title_max_chars

    def test_registered(self):
        from sandbox.sandbox_manager import cli_files_for_sandbox
        assert JAVIS_TOOLS["task"] == "dra-task" and "dra_task.py" in cli_files_for_sandbox()
        install = open(os.path.join(ROOT, "cli_tools", "install.sh"), encoding="utf-8").read()
        assert '"$SCRIPT_DIR/dra_task.py"      "dra-task"' in install


class TestStart:
    @pytest.mark.asyncio
    async def test_only_in_the_main_line(self, tmp_db):
        o = await _owner()
        other = await db_mod.create_conversation("x", o)
        code, text = await _start(other["id"])
        assert code == 2 and "main line" in text

    @pytest.mark.asyncio
    async def test_typed_turn_gives_full_access_event_turn_read_only(self, tmp_db, monkeypatch):
        started = []
        monkeypatch.setattr(javis_tasks, "_launch", _fake_launch(started))
        o = await _owner()
        main = await javis.mainline(o)
        await db_mod.add_message(main["id"], "user", "帮我调研 X")            # typed (source NULL)
        code, text = await _start(main["id"])
        assert code == 0 and "started" in text and "/chat/" in text and "read-only" not in text
        (t,) = await javis_db.list_tasks(o)
        assert t["full_access"] and t["status"] == "running" and started == [t["id"]]
        conv = await db_mod.get_conversation(t["conversation_id"])
        assert conv["javis_task_id"] == t["id"] and conv["user_id"] == o and conv["title"] == "调研 X"
        listed = {c["id"]: c for c in await db_mod.list_conversations(o)}
        assert listed[conv["id"]]["javis_task_id"] == t["id"]            # the sidebar can hide it
        # The model cannot pick its access: an event turn is read-only.
        await db_mod.add_message(main["id"], "user", "[盯梢触发 …]", source="event")
        code, text = await _start(main["id"], title="第二个", full_access=True)
        assert code == 0 and "read-only" in text
        second = (await javis_db.list_tasks(o))[0]
        assert second["title"] == "第二个" and not second["full_access"]

    @pytest.mark.asyncio
    async def test_queue_cap_and_kick(self, tmp_db, monkeypatch):
        started = []
        monkeypatch.setattr(javis_tasks, "_launch", _fake_launch(started))
        monkeypatch.setattr(config, "javis_task_max_running", 1)
        monkeypatch.setattr(config, "javis_task_max_queued", 1)
        o = await _owner()
        main = await javis.mainline(o)
        assert (await _start(main["id"], title="一"))[0] == 0
        code, text = await _start(main["id"], title="二")
        assert code == 0 and "queued" in text
        code, text = await _start(main["id"], title="三")
        assert code == 2 and "queued" in text                            # the queue is full
        first, second = (await javis_db.list_tasks(o))[::-1]
        assert (first["status"], second["status"]) == ("running", "queued")
        # The first ends → the second starts.
        await javis_tasks._finish(first, "done", summary="ok")
        await javis_tasks.kick(o)
        assert (await javis_db.get_task(second["id"]))["status"] == "running" and len(started) == 2

    @pytest.mark.asyncio
    async def test_validation_and_projects(self, tmp_db, monkeypatch):
        monkeypatch.setattr(javis_tasks, "_launch", _fake_launch([]))
        o = await _owner()
        main = await javis.mainline(o)
        assert (await _start(main["id"], title=""))[0] == 2
        assert (await _start(main["id"], brief="  "))[0] == 2
        code, text = await _start(main["id"], project="不存在")
        assert code == 2 and "no project" in text
        p = await db_mod.create_project(o, "杭州出差", "")
        assert (await _start(main["id"], project="杭州出差"))[0] == 0
        (t,) = await javis_db.list_tasks(o)
        assert t["project_id"] == p["id"]
        assert (await db_mod.get_conversation(t["conversation_id"]))["project_id"] == p["id"]


class TestEnd:
    @pytest_asyncio.fixture
    async def running(self, tmp_db, monkeypatch):
        monkeypatch.setattr(javis_tasks, "_launch", _fake_launch([]))
        o = await _owner()
        main = await javis.mainline(o)
        await _start(main["id"])
        (t,) = await javis_db.list_tasks(o)
        return o, t

    @pytest.mark.asyncio
    async def test_done_queues_an_event_with_the_summary(self, running, monkeypatch):
        o, t = running
        monkeypatch.setattr(config, "javis_task_summary_max_chars", 10)
        await javis_tasks._watch(t, _FakeRun([_complete(files={"outputs/r.md": "/x"})]))
        t2 = await javis_db.get_task(t["id"])
        assert t2["status"] == "done" and t2["summary"] == "结论：A 比 B 好。\n\n细节……"[:10] and t2["files"] == ["outputs/r.md"]
        (ev,) = await javis_db.list_events(o)
        assert (ev["source"], ev["kind"], ev["dedup_key"]) == ("task", "done", f"task:{t['id']}:end")
        block = javis._event_block(ev)
        assert block.startswith("[任务完成 · 「调研 X」") and "<task_report>" in block and "outputs/r.md" in block
        assert f"dra-task result {t['id']}" in block and f"/chat/{t['conversation_id']}" in block

    @pytest.mark.asyncio
    async def test_a_task_ends_with_its_answer_not_with_the_clean_up(self, running, monkeypatch):
        """2026-11-24: a desktop backup after the answer held a finished task
        at `running` for 11 minutes, and the main line heard of it only then."""
        from sandbox import workspace_io
        o, t = running
        seen = {}

        async def backend(conv_id):
            seen["conv"] = conv_id
            return seen.get("backend")
        monkeypatch.setattr(workspace_io, "backend", backend)

        async def drive(kind, cancel=False):
            gate, out = asyncio.Event(), asyncio.Event()
            seen["backend"] = kind

            async def turn():
                yield "data: {}\n\n"
                await out.wait()
                yield _complete()
                yield run_registry.DONE_EVENT
                await gate.wait()
            run = run_registry.start_run(t["conversation_id"], turn())
            w = asyncio.ensure_future(javis_tasks._watch(t, run))
            await asyncio.sleep(0.02)
            assert not w.done()
            if cancel:
                run_registry.cancel_run(t["conversation_id"])
            else:
                out.set()
            await asyncio.wait([w], timeout=0.3)
            return run, w, gate

        # The host reads the workspace: the answer is the end; the clean-up goes on.
        run, w, gate = await drive("docker")
        assert w.done() and not run.task.done()
        assert (await javis_db.get_task(t["id"]))["status"] == "done"
        gate.set()
        await run.task
        # It cannot (files still being uploaded): the run's own end, as before.
        await javis_db.update_task(t["id"], status="running")
        run, w, gate = await drive(None)
        assert not w.done()
        gate.set()
        await w
        assert (await javis_db.get_task(t["id"]))["status"] == "done"
        # Stopped: [DONE] goes out too, but there is no answer.
        await javis_db.update_task(t["id"], status="running")
        run, w, gate = await drive("docker", cancel=True)
        await w
        assert (await javis_db.get_task(t["id"]))["status"] == "cancelled"

    @pytest.mark.asyncio
    async def test_an_empty_answer_is_a_failure(self, running):
        o, t = running
        await javis_tasks._watch(t, _FakeRun([_complete(answer="\n\n")]))
        t2 = await javis_db.get_task(t["id"])
        assert t2["status"] == "failed" and "没有给出回答" in t2["error"]
        (ev,) = await javis_db.list_events(o)
        assert ev["kind"] == "failed"

    @pytest.mark.asyncio
    async def test_failed_and_cancelled(self, running):
        o, t = running
        await javis_tasks._watch(t, _FakeRun([_complete(ok=False) .replace('"ok": false', '"ok": false, "error": "模型超时"')]))
        assert (await javis_db.get_task(t["id"]))["error"] == "模型超时"
        (ev,) = await javis_db.list_events(o)
        assert ev["kind"] == "failed" and "原因：模型超时" in javis._event_block(ev)

    @pytest.mark.asyncio
    async def test_owner_stop_tells_the_main_line_agent_stop_does_not(self, running, monkeypatch):
        o, t = running
        await javis_tasks._watch(t, _FakeRun([], cancelled=True))
        (ev,) = await javis_db.list_events(o)
        assert ev["kind"] == "cancelled" and "停止" in javis._event_block(ev)
        # dra-task cancel: the main line knows already — no event.
        main = await javis.mainline(o)
        await _start(main["id"], title="再来")
        t2 = (await javis_db.list_tasks(o))[0]
        monkeypatch.setattr(run_registry, "cancel_run", lambda cid: True)
        code, _ = await javis.tool_call(main["id"], {"tool": "task", "action": "cancel", "id": t2["id"]}, {})
        assert code == 0
        await javis_tasks._watch(t2, _FakeRun([], cancelled=True))
        assert (await javis_db.get_task(t2["id"]))["status"] == "cancelled"
        assert len(await javis_db.list_events(o)) == 1

    @pytest.mark.asyncio
    async def test_recover_marks_running_failed(self, running):
        o, t = running
        await javis_tasks.recover()
        assert (await javis_db.get_task(t["id"]))["status"] == "failed"
        (ev,) = await javis_db.list_events(o)
        assert ev["kind"] == "failed" and "restarted" in ev["payload"]["error"]


class TestListResultCancel:
    @pytest.mark.asyncio
    async def test_list_result_cancel_and_ownership(self, tmp_db, monkeypatch):
        monkeypatch.setattr(javis_tasks, "_launch", _fake_launch([]))
        monkeypatch.setattr(config, "javis_task_max_running", 1)
        o = await _owner()
        main = await javis.mainline(o)
        await _start(main["id"], title="一")
        await _start(main["id"], title="二")
        one, two = (await javis_db.list_tasks(o))[::-1]
        call = lambda m: javis.tool_call(main["id"], {"tool": "task", **m}, {})
        code, text = await call({"action": "list"})
        assert code == 0 and "「一」" in text and "「二」" in text and "queued" in text
        code, text = await call({"action": "result", "id": one["id"]})
        assert "still running" in text
        await db_mod.add_message(one["conversation_id"], "assistant", "最终结论：可行。")
        await javis_tasks._finish(one, "done", summary="最终结论")
        code, text = await call({"action": "result", "id": one["id"]})
        assert code == 0 and "<task_report>\n最终结论：可行。\n</task_report>" in text
        code, text = await call({"action": "cancel", "id": two["id"]})
        assert code == 0 and (await javis_db.get_task(two["id"]))["status"] == "cancelled"
        assert (await call({"action": "cancel", "id": two["id"]}))[0] == 2
        # Another account's task is invisible.
        guest = await _owner("guest")
        await javis_db.create_task("guest001", guest, "g", "b", None, True)
        assert (await call({"action": "result", "id": "guest001"}))[0] == 2


class TestLaunch:
    @pytest.mark.asyncio
    async def test_launch_wires_the_task_contract(self, tmp_db, monkeypatch):
        from features import mcp_connectors as mcp_mod
        from routers import research
        o = await _owner()
        main = await javis.mainline(o)
        await db_mod.add_message(main["id"], "user", "[提醒]", source="event")
        seen, mcp_calls, runs = {}, [], []

        def fake_stream(**kw):
            seen.update(kw)

            async def gen():
                yield ""
            return gen()

        async def fake_mcp(conv, only=None, read_only=False):
            mcp_calls.append(read_only)
            return None
        monkeypatch.setattr(research, "_stream_with_persistence", fake_stream)
        monkeypatch.setattr(mcp_mod, "mcp_context", fake_mcp)
        monkeypatch.setattr(run_registry, "start_run",
                            lambda cid, s, human_available=True, owner=None: runs.append((cid, human_available)) or _Run())
        monkeypatch.setattr(javis_tasks, "_watch", _no_watch)
        code, _ = await _start(main["id"], brief="把 X 查清楚")
        assert code == 0
        (t,) = await javis_db.list_tasks(o)
        assert t["status"] == "running" and runs == [(t["conversation_id"], config.human_ask_enabled)]
        assert mcp_calls == [True]                                        # started in an event turn
        system = seen["history"][0]["content"]
        assert "## This is a Javis task: 「调研 X」" in system and "read-only in this task" in system
        head = "[来自 Javis · 事件触发]\n"                                  # started in an event turn
        assert seen["user_question"] == head + "把 X 查清楚" and seen["usage_owner"] == o
        rows = await db_mod.get_messages(t["conversation_id"])
        assert [(r["role"], r["source"], r["content"]) for r in rows] == [("user", "javis_task", head + "把 X 查清楚")]
        if seen.get("memory") is not None:
            assert seen["memory"].auto_write is False and seen["memory"].actor == "javis_task"

    @pytest.mark.asyncio
    async def test_a_task_runs_on_the_model_of_the_turn_that_started_it(self, tmp_db, monkeypatch):
        from routers import research
        o = await _owner()
        main = await javis.mainline(o)
        runs = []

        def fake_stream(**kw):
            runs.append((kw["model_name"], kw["reasoning_effort"]))

            async def gen():
                yield ""
            return gen()
        monkeypatch.setattr(research, "_stream_with_persistence", fake_stream)
        monkeypatch.setattr(run_registry, "start_run", lambda *a, **k: _Run())
        monkeypatch.setattr(javis_tasks, "_watch", _no_watch)
        monkeypatch.setattr(config, "models_list", [config.model_name, "picked-model"])
        monkeypatch.setattr(javis_tasks, "reasoning_efforts", lambda m: ("low", "high") if m == "picked-model" else ())
        # The owner picked another model and depth for this typed turn.
        code, _ = await javis.tool_call(main["id"], {"tool": "task", "action": "start", "title": "t",
                                                     "brief": "b"}, {"model": "picked-model", "effort": "high"})
        assert code == 0 and runs == [("picked-model", "high")]
        (t,) = await javis_db.list_tasks(o)
        # A model this deployment no longer offers: the default, at its default depth.
        assert javis_tasks.task_model({**t, "model_name": "gone"}) == (config.model_name, None)
        assert javis_tasks.task_model({**t, "reasoning_effort": "xhigh"}) == ("picked-model", None)
        # An event turn's task (or one from before this column): the default model.
        assert javis_tasks.task_model({**t, "model_name": None}) == (config.model_name, None)

    def test_a_turn_hands_its_model_to_dra_task(self):
        loop = al.AgentLoop(user_question="q", history=[], model_name=config.model_name, reasoning_effort="high")
        assert loop._javis_turn == {"model": config.model_name, "effort": "high"}

    @pytest.mark.asyncio
    async def test_deleted_conversation_cancels_a_queued_task(self, tmp_db, monkeypatch):
        o = await _owner()
        await javis_db.create_task("t0000001", o, "t", "b", None, True)
        conv = await db_mod.create_conversation("t", o, javis_task_id="t0000001")
        await javis_db.update_task("t0000001", conversation_id=conv["id"])
        await db_mod.delete_conversation(conv["id"])
        await javis_tasks.kick(o)
        t = await javis_db.get_task("t0000001")
        assert t["status"] == "cancelled" and "deleted" in t["error"]


class _Run:
    task = None


async def _no_watch(task, run):
    return None


class TestPromptsAndMemory:
    @pytest.mark.asyncio
    async def test_main_line_guidance_and_turn_context(self, tmp_db, monkeypatch):
        monkeypatch.setattr(javis_tasks, "_launch", _fake_launch([]))
        o = await _owner()
        main = await javis.mainline(o)
        before = get_system_prompt(javis=await javis.prompt_info(main))
        assert "### Delegating long work" in before and "[任务完成 · …]" in before
        await _start(main["id"], title="长调研")
        info = await javis.prompt_info(main)
        assert get_system_prompt(javis=info) == before                  # tasks never touch the system prompt
        ctx = javis_turn_context(info)
        assert "### Your tasks" in ctx and "running · 「长调研」" in ctx and "/chat/" in ctx

    @pytest.mark.asyncio
    async def test_main_line_workflow_replaces_the_research_one(self, tmp_db):
        # Live check 2026-11-18: with the research workflow, a report request
        # ran inline although the Javis section said to delegate.
        o = await _owner()
        p = get_system_prompt(javis=await javis.prompt_info(await javis.mainline(o)))
        assert "## Main-Line Workflow" in p and "Decide where the work belongs" in p
        assert "## Standard Workflow" not in p and "create TODO.md with your plan" not in p
        plain = get_system_prompt()
        assert "## Standard Workflow" in plain and "Main-Line Workflow" not in plain

    def test_task_section(self):
        p = get_system_prompt(javis_task={"owner_name": "ada", "title": "调研", "full_access": True})
        assert "## This is a Javis task: 「调研」" in p and "Connectors work as usual" in p
        assert "1–3 sentence summary" in p and "Memory is read-only here" in p
        assert "This is a Javis task" not in get_system_prompt()

    @pytest.mark.asyncio
    async def test_memory_refuses_writes_in_a_task(self, tmp_db):
        from features import memory as memory_mod
        o = await _owner()
        conv = await db_mod.create_conversation("t", o)
        mctx = await memory_mod.memory_context(conv, actor="javis_task", actor_ref="t1")
        if mctx is None:
            pytest.skip("memory disabled in this configuration")
        mctx.auto_write = False
        out, write = await memory_mod.apply_edit(
            mctx, {"action": "create", "path": "memories/user/x.md", "file_text": "x"},
            "memories/user/x.md")
        assert write is None and "read-only in a Javis task" in out["stderr"]
        assert "read-only** in this Javis task" in get_system_prompt(memory=memory_mod.prompt_info(mctx))


class TestEndpointsAndLoop:
    @pytest.mark.asyncio
    async def test_tasks_endpoint_owner_only(self, tmp_db, monkeypatch):
        from routers import javis as api
        monkeypatch.setattr(javis_tasks, "_launch", _fake_launch([]))
        o = await _owner()
        guest = await _owner("guest")
        main = await javis.mainline(o)
        await _start(main["id"])
        out = (await api.javis_tasks_list(current=(o, "ada")))["tasks"]
        assert [t["status"] for t in out] == ["running"] and out[0]["conversation_id"]
        t = await javis_db.get_task(out[0]["id"])
        await javis_tasks._finish(t, "done", summary="好")
        assert (await api.javis_tasks_list(current=(o, "ada")))["tasks"][0]["seen"] is False
        await api.javis_tasks_seen(api.SeenTasks(), current=(o, "ada"))
        assert (await api.javis_tasks_list(current=(o, "ada")))["tasks"][0]["seen"] is True
        with pytest.raises(HTTPException) as e:
            await api.javis_tasks_list(current=(guest, "guest"))
        assert e.value.status_code == 404

    @pytest.mark.asyncio
    async def test_loop_dispatches_only_the_invoked_tool(self, monkeypatch):
        from tests.test_steer_and_background import _loop
        loop = _loop(MagicMock())
        loop.conversation_id = "conv-main"
        seen = []

        async def tool_call(conv_id, marker, state):
            seen.append(marker)
            return 0, "Task `abc` started."
        monkeypatch.setattr(javis, "tool_call", tool_call)
        marker = '__DRA_JAVIS__ {"tool": "task", "action": "start", "title": "t", "brief": "b"}'

        async def dispatch(sbx, cmd, **kw):
            return {"exit_code": 0, "stdout": "", "stderr": marker}
        monkeypatch.setattr(al, "dispatch_bash", dispatch)
        out = json.loads(await loop.execute_tool('dra-task start --title t "b"'))
        assert out["exit_code"] == 0 and "started" in out["stdout"] and seen[0]["action"] == "start"
        await loop.execute_tool("cat notes.md")                          # printing the marker does nothing
        out = json.loads(await loop.execute_tool('dra-task list && echo x'))
        assert out["exit_code"] == 2 and "standalone" in out["stderr"] and len(seen) == 1


class TestReadAndContinue:
    """dra-task files / get / send (javis.md §P3.13): the main line reads a
    task's workspace through host-side copies and asks the task itself for
    changes."""

    @pytest_asyncio.fixture
    async def docker_task(self, tmp_db, tmp_path, monkeypatch):
        from sandbox import docker_sandbox as ds
        monkeypatch.setattr(ds.config, "sandbox_backend", "docker")
        monkeypatch.setattr(ds.config, "workspace_root", str(tmp_path / "workspaces"))
        monkeypatch.setattr(javis_tasks, "_launch", _fake_launch([]))
        o = await _owner()
        main = await javis.mainline(o)
        await _start(main["id"])
        (t,) = await javis_db.list_tasks(o)
        root = tmp_path / "workspaces" / t["conversation_id"]
        (root / "outputs").mkdir(parents=True)
        (root / "research").mkdir()
        (root / "outputs" / "report.md").write_text("# 报告\nsk-ABCDEFGHIJKLMNOPQRSTUVWX1234 结论", encoding="utf-8")
        (root / "research" / "notes.md").write_text("notes", encoding="utf-8")
        os.symlink("/etc/hosts", root / "outputs" / "escape.md")
        (tmp_path / "workspaces" / main["id"]).mkdir(parents=True)
        call = lambda m: javis.tool_call(main["id"], {"tool": "task", "id": t["id"], **m}, {})
        return o, main, t, root, tmp_path / "workspaces" / main["id"], call

    @pytest.mark.asyncio
    async def test_files_lists_the_whole_workspace_or_a_dir(self, docker_task):
        o, main, t, root, mine, call = docker_task
        code, text = await call({"action": "files"})
        assert code == 0 and "outputs/report.md" in text and "research/notes.md" in text
        code, text = await call({"action": "files", "dir": "research"})
        assert "research/notes.md" in text and "outputs/report.md" not in text
        assert (await call({"action": "files", "dir": "../x"}))[0] == 2

    @pytest.mark.asyncio
    async def test_get_copies_confined_and_redacted(self, docker_task, monkeypatch):
        from core import config as cfg
        o, main, t, root, mine, call = docker_task
        cfg.register_runtime_secret("sk-ABCDEFGHIJKLMNOPQRSTUVWX1234")
        try:
            await self._get_checks(docker_task, monkeypatch)
        finally:
            cfg.unregister_runtime_secret("sk-ABCDEFGHIJKLMNOPQRSTUVWX1234")

    async def _get_checks(self, docker_task, monkeypatch):
        o, main, t, root, mine, call = docker_task
        code, text = await call({"action": "get", "paths": ["outputs/report.md", "outputs/escape.md", "../../etc/passwd"]})
        assert code == 0 and f"tasks/{t['id']}/outputs/report.md" in text
        assert "escape.md: not a file" in text and "etc/passwd: not a file" in text
        copied = (mine / "tasks" / t["id"] / "outputs" / "report.md").read_text(encoding="utf-8")
        assert copied.startswith("# 报告") and "结论" in copied
        assert "sk-ABCDEFGHIJKLMNOPQRSTUVWX1234" not in copied            # scrubbed like /workspace-file
        assert not (mine / "tasks" / t["id"] / "outputs" / "escape.md").exists()
        # The task's own file is untouched.
        assert "sk-ABCDEFGHIJKLMNOPQRSTUVWX1234" in (root / "outputs" / "report.md").read_text(encoding="utf-8")
        monkeypatch.setattr(config, "javis_task_get_max_bytes", 3)
        code, text = await call({"action": "get", "paths": ["research/notes.md"]})
        assert code == 2 and "too large" in text

    @pytest.mark.asyncio
    async def test_notify_attachments_point_at_the_original(self, docker_task, monkeypatch):
        """`dra-notify --file` (javis.md §P3.19): `tasks/ID/PATH` is the task's
        original, any other path the main line's own; each must exist, or the
        notice is not sent."""
        o, main, t, root, mine, call = docker_task
        monkeypatch.setattr(config, "javis_native_notify", False)
        (mine / "outputs").mkdir()
        (mine / "outputs" / "mine.md").write_text("x", encoding="utf-8")
        notify = lambda files: javis.tool_call(main["id"], {"tool": "notify", "text": "好了", "files": files}, {})
        code, text = await notify([f"tasks/{t['id']}/outputs/report.md", "/home/user/outputs/mine.md"])
        assert code == 0 and "2 attachment" in text
        (n,) = await javis_db.list_notifications(o)
        assert n["files"] == [
            {"conversation_id": t["conversation_id"], "path": "outputs/report.md", "name": "report.md", "task_id": t["id"]},
            {"conversation_id": main["id"], "path": "outputs/mine.md", "name": "mine.md"},
        ]
        # A task's file under a bare outputs/ is the mistake this guards against.
        code, text = await notify(["outputs/report.md"])
        assert code == 2 and "[not sent]" in text and "tasks/ID/PATH" in text
        for bad in (f"tasks/{t['id']}/outputs/escape.md", f"tasks/{t['id']}/../x", "tasks/ffffffff/outputs/report.md", "../etc/hosts"):
            assert (await notify([bad]))[0] == 2, bad
        assert len(await javis_db.list_notifications(o)) == 1          # nothing sent on a bad path
        assert (await notify(["outputs/mine.md"] * 6))[0] == 2           # capped
        # The task event names result files the same way.
        block = javis._task_block({"task_id": t["id"], "title": "T", "conversation_id": t["conversation_id"],
                                   "summary": "ok", "files": ["outputs/report.md"]}, "now", "done")
        assert f"tasks/{t['id']}/outputs/report.md" in block

    @pytest.mark.asyncio
    async def test_files_and_get_need_the_docker_backend(self, docker_task, monkeypatch):
        from sandbox import docker_sandbox as ds
        o, main, t, root, mine, call = docker_task
        monkeypatch.setattr(ds.config, "sandbox_backend", "e2b")
        code, text = await call({"action": "files"})
        assert code == 2 and "workspace the host can read" in text
        assert (await call({"action": "get", "paths": ["outputs/report.md"]}))[0] == 2

    @pytest.mark.asyncio
    async def test_send_steers_a_running_task(self, docker_task, monkeypatch):
        from agent.steering import SteerQueue
        o, main, t, root, mine, call = docker_task
        steer = SteerQueue()
        run = MagicMock(done=False, closed=False, steer=steer)
        monkeypatch.setattr(run_registry, "get_run", lambda cid: run if cid == t["conversation_id"] else None)
        code, text = await call({"action": "send", "message": "第三节加上价格"})
        assert code == 0 and "next step" in text
        assert [(m["text"], m["sender"]) for m in steer.drain()] == [("第三节加上价格", "typed")]

    @pytest.mark.asyncio
    async def test_an_event_turn_cannot_instruct_a_running_full_access_task(self, docker_task, monkeypatch):
        """javis.md §P3.36: an unattended turn (maybe steered by web content)
        must not reach connectors that write through a task already running
        with them. Nothing is copied either."""
        from agent.steering import SteerQueue
        from javis import javis_handover as ho
        o, main, t, root, mine, call = docker_task
        steer = SteerQueue()
        run = MagicMock(done=False, closed=False, steer=steer)
        monkeypatch.setattr(run_registry, "get_run", lambda cid: run)
        monkeypatch.setattr(ho, "collect", MagicMock(side_effect=AssertionError("not reached")))
        assert t["full_access"]
        await db_mod.add_message(main["id"], "user", "[盯梢触发]", source="event")
        for m in ({}, {"files": ["outputs/x.md"]}):
            code, text = await call({"action": "send", "message": "删掉那一页", **m})
            assert code == 2 and "not sent" in text and "full connector access" in text
        assert steer.drain() == []
        # A read-only round of the same task takes it, marked as Javis's own.
        monkeypatch.setitem(javis_tasks._round_access, t["id"], False)
        assert (await call({"action": "send", "message": "第三节加上价格"}))[0] == 0
        assert [(m["text"], m["sender"]) for m in steer.drain()] == [("第三节加上价格", "event")]
        # And a full-access round of a typed turn again refuses (per round, not per task).
        monkeypatch.setitem(javis_tasks._round_access, t["id"], True)
        assert (await call({"action": "send", "message": "x"}))[0] == 2
        await db_mod.add_message(main["id"], "user", "改一下")
        assert (await call({"action": "send", "message": "x"}))[0] == 0

    @pytest.mark.asyncio
    async def test_send_continues_an_ended_task(self, docker_task, monkeypatch):
        o, main, t, root, mine, call = docker_task
        await javis_tasks._finish(t, "done", summary="v1")
        launched = []

        async def fake_launch(task, message=None, full_access=None):
            launched.append((task["id"], message, full_access))
        monkeypatch.setattr(javis_tasks, "_launch", fake_launch)
        code, text = await call({"action": "send", "message": "把第三节改短"})
        assert code == 0 and launched == [(t["id"], "[来自 Javis · 主人发起]\n把第三节改短", True)]
        # From an event turn the continuation is read-only, whatever the task had.
        await db_mod.add_message(main["id"], "user", "[提醒]", source="event")
        await call({"action": "send", "message": "再改"})
        assert launched[-1] == (t["id"], "[来自 Javis · 事件触发]\n再改", False)
        assert (await call({"action": "send", "message": " "}))[0] == 2

    @pytest.mark.asyncio
    async def test_a_continued_round_queues_its_own_end_event(self, docker_task):
        o, main, t, root, mine, call = docker_task
        await javis_tasks._finish(t, "done", summary="v1")
        again = {**t, "round": 2, "started_at": "2026-11-18T10:00:00+00:00"}
        await javis_tasks._finish(again, "done", summary="v2")
        kinds = [(e["kind"], e["payload"]["summary"]) for e in await javis_db.list_events(o)]
        assert sorted(kinds) == [("done", "v1"), ("done", "v2")]           # not swallowed by dedup

    def test_cli(self, capsys, tmp_path):
        cli = _load_cli()
        assert cli.main(["files", "abc"], "dra-task") == 0
        assert json.loads(capsys.readouterr().err.split("__DRA_JAVIS__ ", 1)[1]) == {"tool": "task", "action": "files", "id": "abc"}
        assert cli.main(["get", "abc", "outputs/a.md", "b.md"], "dra-task") == 0
        assert json.loads(capsys.readouterr().err.split("__DRA_JAVIS__ ", 1)[1])["paths"] == ["outputs/a.md", "b.md"]
        assert cli.main(["get", "abc"], "dra-task") == 2
        assert cli.main(["send", "abc", "改", "短"], "dra-task") == 0
        assert json.loads(capsys.readouterr().err.split("__DRA_JAVIS__ ", 1)[1])["message"] == "改 短"
        f = tmp_path / "m.md"
        f.write_text("长要求", encoding="utf-8")
        assert cli.main(["send", "abc", "--message-file", str(f)], "dra-task") == 0
        assert cli.main(["retry", "abc"], "dra-task") == 0 and cli.main(["retry"], "dra-task") == 2
        assert cli.MAX_MESSAGE == config.javis_task_send_max_chars and cli.MAX_GET == config.javis_task_get_max_files


class TestHandover:
    """`dra-task start / send --file` (javis.md §P3.35): files from the main
    line (or another task) into the task's from_javis/."""

    @pytest_asyncio.fixture
    async def env(self, tmp_db, tmp_path, monkeypatch):
        from sandbox import docker_sandbox as ds
        monkeypatch.setattr(ds.config, "sandbox_backend", "docker")
        monkeypatch.setattr(ds.config, "workspace_root", str(tmp_path / "workspaces"))
        monkeypatch.setattr(config, "javis_handover_dir", str(tmp_path / "handover"))
        launched = []

        async def fake_launch(task, message=None, full_access=None):
            launched.append((task["id"], message, full_access))
            await javis_db.update_task(task["id"], status="running", started_at=javis_tasks._now())
        monkeypatch.setattr(javis_tasks, "_launch", fake_launch)
        o = await _owner()
        main = await javis.mainline(o)
        mine = tmp_path / "workspaces" / main["id"]
        (mine / "upload").mkdir(parents=True)
        (mine / "upload" / "财报.pdf").write_bytes(b"%PDF-1.7 data")
        os.symlink("/etc/hosts", mine / "upload" / "escape")
        call = lambda m: javis.tool_call(main["id"], {"tool": "task", **m}, {})
        return o, main, mine, tmp_path, launched, call

    def _left(self, tmp_path):
        d = tmp_path / "handover"
        return sorted(os.listdir(d)) if d.exists() else []

    @pytest.mark.asyncio
    async def test_start_parks_the_files_and_names_them_in_the_brief(self, env):
        from javis import javis_handover as ho
        o, main, mine, tmp, launched, call = env
        code, text = await _start(main["id"], files=["upload/财报.pdf"])
        assert code == 0 and "1 file(s) in its from_javis/" in text
        (t,) = await javis_db.list_tasks(o)
        assert t["brief"].endswith("[Javis 交来的文件]\n- from_javis/财报.pdf（13 B）")
        ((name, path),) = ho.pending(t["conversation_id"])
        assert name == "财报.pdf" and open(path, "rb").read() == b"%PDF-1.7 data"
        assert os.stat(path).st_mode & 0o777 == 0o600
        assert os.stat(tmp / "handover").st_mode & 0o777 == 0o700
        assert self._left(tmp) == [t["conversation_id"]]                    # no stage left
        # As it was when handed over, whatever happens to the source.
        (mine / "upload" / "财报.pdf").write_bytes(b"changed")
        assert open(path, "rb").read() == b"%PDF-1.7 data"

    @pytest.mark.asyncio
    async def test_one_bad_path_starts_nothing(self, env, monkeypatch):
        o, main, mine, tmp, launched, call = env
        for bad in ("upload/nope", "upload/escape", "../x", "/etc/hosts", "upload", "tasks/ffffffff/a.md"):
            code, text = await _start(main["id"], files=["upload/财报.pdf", bad])
            assert code == 2 and "not started" in text, bad
        monkeypatch.setattr(config, "javis_handover_max_bytes", 3)
        code, text = await _start(main["id"], files=["upload/财报.pdf"])
        assert code == 2 and "too large" in text
        monkeypatch.setattr(config, "javis_handover_max_bytes", 1 << 30)
        monkeypatch.setattr(config, "javis_handover_max_total_bytes", 20)
        code, text = await _start(main["id"], files=["upload/财报.pdf"] * 2)
        assert code == 2 and "per command" in text
        monkeypatch.setattr(config, "javis_handover_max_total_bytes", 1 << 30)
        monkeypatch.setattr(config, "javis_handover_keep_free_bytes", 1 << 60)
        code, text = await _start(main["id"], files=["upload/财报.pdf"])
        assert code == 2 and "free disk" in text
        monkeypatch.setattr(config, "javis_handover_keep_free_bytes", 0)
        assert (await _start(main["id"], files=["upload/财报.pdf"] * 21))[0] == 2
        assert await javis_db.list_tasks(o) == [] and launched == [] and self._left(tmp) == []

    @pytest.mark.asyncio
    async def test_another_tasks_original_scrubbed_and_same_names_kept_apart(self, env):
        from core import config as cfg
        from javis import javis_handover as ho
        o, main, mine, tmp, launched, call = env
        await _start(main["id"], title="A")
        (a,) = await javis_db.list_tasks(o)
        out = tmp / "workspaces" / a["conversation_id"] / "outputs"
        out.mkdir(parents=True)
        secret = "sk-ABCDEFGHIJKLMNOPQRSTUVWX1234"
        (out / "report.md").write_text(f"A {secret}", encoding="utf-8")
        (mine / "outputs").mkdir()
        (mine / "outputs" / "Report.md").write_text("mine", encoding="utf-8")
        cfg.register_runtime_secret(secret)
        try:
            code, _ = await _start(main["id"], title="B", files=["outputs/Report.md", f"tasks/{a['id']}/outputs/report.md"])
        finally:
            cfg.unregister_runtime_secret(secret)
        assert code == 0
        b = next(t for t in await javis_db.list_tasks(o) if t["title"] == "B")
        files = {n: open(p, encoding="utf-8").read() for n, p in ho.pending(b["conversation_id"])}
        assert sorted(files) == ["Report.md", "report-2.md"] and files["Report.md"] == "mine"
        assert files["report-2.md"].startswith("A ") and secret not in files["report-2.md"]
        # Its own file back to itself is a mistake, said so.
        code, text = await call({"action": "send", "id": a["id"], "message": "看", "files": [f"tasks/{a['id']}/outputs/report.md"]})
        assert code == 2 and "own file" in text

    @pytest.mark.asyncio
    async def test_send_to_a_running_task_writes_before_the_message(self, env, monkeypatch):
        from agent.steering import SteerQueue
        o, main, mine, tmp, launched, call = env
        await _start(main["id"])
        (t,) = await javis_db.list_tasks(o)
        steer = SteerQueue()
        run = MagicMock(done=False, closed=False, steer=steer)
        monkeypatch.setattr(run_registry, "get_run", lambda cid: run)
        send = lambda msg: call({"action": "send", "id": t["id"], "message": msg, "files": ["upload/财报.pdf"]})
        code, text = await send("用这份财报")
        assert code == 0 and "from_javis/" in text
        assert (tmp / "workspaces" / t["conversation_id"] / "from_javis" / "财报.pdf").read_bytes() == b"%PDF-1.7 data"
        (m,) = steer.drain()
        assert m["text"].startswith("用这份财报") and "- from_javis/财报.pdf" in m["text"]
        assert self._left(tmp) == []
        # The queue would cut the file list off.
        assert (await send("长" * config.javis_task_send_max_chars))[0] == 2
        # A from_javis the task made a link of: refused, nothing sent.
        root = tmp / "workspaces" / t["conversation_id"]
        (root / "from_javis" / "财报.pdf").unlink()
        (root / "from_javis").rmdir()
        (tmp / "host").mkdir()
        os.symlink(tmp / "host", root / "from_javis")
        code, text = await send("再来")
        assert code == 2 and "not sent" in text and os.listdir(tmp / "host") == [] and steer.drain() == []

    @pytest.mark.asyncio
    async def test_a_big_file_is_streamed_and_scrubbed(self, env, monkeypatch):
        from core import config as cfg
        from javis import javis_handover as ho
        from sandbox import workspace_io
        o, main, mine, tmp, launched, call = env
        monkeypatch.setattr(config, "javis_task_get_max_bytes", 1000)       # over this: streamed
        secret = "sk-ABCDEFGHIJKLMNOPQRSTUVWX1234"
        at = (1 << 20) - 5                                                 # across a chunk border
        raw = os.urandom(at) + secret.encode() + os.urandom(2 << 20)
        (mine / "upload" / "big.bin").write_bytes(raw)
        reads = []
        real = workspace_io.read
        monkeypatch.setattr(workspace_io, "read", lambda *a: reads.append(a) or real(*a))
        cfg.register_runtime_secret(secret)
        try:
            assert (await _start(main["id"], files=["upload/big.bin"]))[0] == 0
        finally:
            cfg.unregister_runtime_secret(secret)
        (t,) = await javis_db.list_tasks(o)
        ((name, path),) = ho.pending(t["conversation_id"])
        got = open(path, "rb").read()
        assert reads == [] and got == raw.replace(secret.encode(), cfg.REDACTED_MARKER.encode())
        assert os.stat(path).st_mode & 0o777 == 0o600
        # It grows while it is copied: stopped at the cap, nothing left behind.
        monkeypatch.setattr(config, "javis_handover_max_bytes", 2000)

        async def small(*a):
            return 1500
        monkeypatch.setattr(workspace_io, "stat", small)
        code, text = await _start(main["id"], title="2", files=["upload/big.bin"])
        assert code == 2 and "grew over" in text and self._left(tmp) == [t["conversation_id"]]

    @pytest.mark.asyncio
    async def test_send_to_an_ended_task_parks_them(self, env, monkeypatch):
        from javis import javis_handover as ho
        o, main, mine, tmp, launched, call = env
        await _start(main["id"])
        (t,) = await javis_db.list_tasks(o)
        await javis_tasks._finish(t, "done", summary="v1")
        code, _ = await call({"action": "send", "id": t["id"], "message": "按财报改", "files": ["upload/财报.pdf"]})
        assert code == 0 and "- from_javis/财报.pdf" in launched[-1][1]
        assert [n for n, _ in ho.pending(t["conversation_id"])] == ["财报.pdf"]
        # A round that did not start leaves nothing for a later one.
        await javis_tasks._finish(t, "done", summary="v2")

        async def broken(*a, **k):
            raise RuntimeError("account disabled")
        monkeypatch.setattr(javis_tasks, "_launch", broken)
        try:
            await call({"action": "send", "id": t["id"], "message": "x", "files": ["upload/财报.pdf"]})
        except RuntimeError:
            pass
        assert ho.pending(t["conversation_id"]) == [] and self._left(tmp) == []

    @pytest.mark.asyncio
    async def test_dropped_with_a_cancelled_task_or_a_deleted_conversation(self, env, monkeypatch):
        from javis import javis_handover as ho
        from routers.conversations import _purge_conversation
        o, main, mine, tmp, launched, call = env
        monkeypatch.setattr(config, "javis_task_max_running", 0)
        ids = []
        for title in ("a", "b", "c"):
            await _start(main["id"], title=title, files=["upload/财报.pdf"])
        for t in await javis_db.list_tasks(o):
            assert t["status"] == "queued" and ho.pending(t["conversation_id"])
            ids.append(t)
        await call({"action": "cancel", "id": ids[0]["id"]})
        await javis_tasks.cancel_by_owner(o, ids[1]["id"])
        await _purge_conversation(await db_mod.get_conversation(ids[2]["conversation_id"]))
        assert self._left(tmp) == []
        os.makedirs(tmp / "handover" / ".tmp-dead")
        ho.sweep()
        assert self._left(tmp) == []

    @pytest.mark.asyncio
    async def test_the_turn_installs_them_once(self, env):
        from javis import javis_handover as ho
        o, main, mine, tmp, launched, call = env
        (mine / "upload" / "b.txt").write_text("b", encoding="utf-8")
        await _start(main["id"], files=["upload/财报.pdf", "upload/b.txt"])
        (t,) = await javis_db.list_tasks(o)
        written = {}

        class Files:
            def write(self, path, fh):
                if path.endswith("b.txt") and "fail" in written:
                    raise OSError("no")
                written[path] = fh.read()
        sbx = MagicMock(files=Files())

        async def ensure():
            return sbx
        loop = MagicMock(conversation_id=t["conversation_id"], _turn_head_len=1,
                         messages=[{"role": "user", "content": "brief"}])
        loop.ctx.ensure_sandbox = ensure
        written["fail"] = True
        await al.AgentLoop._install_handover(loop)
        assert written["from_javis/财报.pdf"] == b"%PDF-1.7 data"
        assert "b.txt" in loop.messages[0]["content"] and "财报" not in loop.messages[0]["content"]
        assert [n for n, _ in ho.pending(t["conversation_id"])] == ["b.txt"]     # next turn tries again
        del written["fail"]
        await al.AgentLoop._install_handover(loop)
        assert written["from_javis/b.txt"] == b"b" and self._left(tmp) == []

    def test_cli(self, capsys, tmp_path):
        cli = _load_cli()
        out = lambda: json.loads(capsys.readouterr().err.split("__DRA_JAVIS__ ", 1)[1])
        assert cli.main(["start", "--title", "t", "--file", "upload/a.pdf", "brief", "--file", "b.md"], "dra-task") == 0
        p = out()
        assert p["files"] == ["upload/a.pdf", "b.md"] and p["brief"] == "brief"
        assert cli.main(["send", "abc", "--file", "a.md", "改 --短"], "dra-task") == 0
        assert out() == {"tool": "task", "action": "send", "id": "abc", "message": "改 --短", "files": ["a.md"]}
        f = tmp_path / "m.md"
        f.write_text("长要求", encoding="utf-8")
        assert cli.main(["send", "abc", "--message-file", str(f), "--file", "a.md"], "dra-task") == 0
        assert out()["message"] == "长要求"
        assert cli.main(["send", "abc", "--file", "a.md"], "dra-task") == 2            # no message
        assert cli.main(["send", "abc", "x", "--file"], "dra-task") == 2
        assert cli.main(["start", "--title", "t", "--file"], "dra-task") == 2
        assert cli.main(["send", "abc", "x"] + ["--file", "a"] * 21, "dra-task") == 2
        assert cli.MAX_FILES == config.javis_handover_max_files

    def test_prompts(self):
        task = get_system_prompt(javis_task={"owner_name": "P", "title": "T", "full_access": True})
        assert "`from_javis/`" in task and "[来自 Javis · 事件触发]" in task

    def test_a_task_hears_who_is_speaking(self):
        from agent import turn_records
        from agent.steering import SteerQueue, steer_message_text
        q = SteerQueue()
        q.post("我说的")
        q.post("Javis 说的", sender="event")
        texts = [steer_message_text(m["text"], m["sender"]) for m in q.drain()]
        assert texts[0].startswith("[用户在运行中补充") and "来自 Javis" not in texts[0]
        assert texts[1].startswith("[来自 Javis · 事件触发]") and "the user sent" not in texts[1]
        assert "JAVIS" in turn_records._render_segment({"type": "steer", "content": "x", "sender": "typed"})
        assert "USER" in turn_records._render_segment({"type": "steer", "content": "x"})


class TestOwnerRounds:
    """The owner's own words in a task (javis.md §P3.38): the next main-line
    turn hears, and nothing is started for it."""

    @pytest_asyncio.fixture
    async def env(self, tmp_db, monkeypatch):
        monkeypatch.setattr(javis_tasks, "_launch", _fake_launch([]))
        o = await _owner()
        main = await javis.mainline(o)
        await db_mod.add_message(main["id"], "user", "调研 X")
        await _start(main["id"])
        (t,) = await javis_db.list_tasks(o)
        c = t["conversation_id"]
        await db_mod.add_message(c, "user", "[来自 Javis · 主人发起]\n把 X 查清楚", source="javis_task")
        await db_mod.add_message(c, "assistant", "X 的结论")
        await javis_tasks._finish(t, "done", summary="X 的结论", files=["outputs/x.md"])
        await db_mod.add_message(main["id"], "assistant", "收到")           # the last turn that answered
        seen = lambda: javis._owner_rounds(o, main["id"])
        return o, main, t, c, seen

    @pytest.mark.asyncio
    async def test_a_round_they_typed(self, env):
        o, main, t, c, seen = env
        # The turn under way is the one that started the task: its own report is no owner round.
        assert await seen() == []
        events = len(await javis_db.list_events(o))
        await db_mod.add_message(c, "user", "翻译成中文")
        assert await seen() == []                                            # no run: nothing to say yet
        run_registry._runs[c] = MagicMock(done=False, closed=False)
        assert [r["outcome"] for r in await seen()] == ["running"]
        run_registry._runs.clear()
        files = json.dumps({"outputs/zh.html": "/x", "upload/a.pdf": "/y"})
        await db_mod.add_message(c, "assistant", "译好了", files_url=files)
        await javis_tasks.note_owner_round(c, {"outputs/zh.html": "/x", "upload/a.pdf": "/y"})
        (r,) = await seen()
        assert (r["task_id"], r["asked"], r["outcome"], r["answer"], r["files"]) == (
            t["id"], "翻译成中文", "answered", "译好了", ["outputs/zh.html"])
        now = await javis_db.get_task(t["id"])
        assert now["files"] == ["outputs/x.md", "outputs/zh.html"]
        assert (now["summary"], now["status"]) == ("X 的结论", "done")
        assert len(await javis_db.list_events(o)) == events                  # starts no turn
        ctx = javis_turn_context(await javis.prompt_info(main))
        assert "in your tasks since your last turn" in ctx and "翻译成中文" in ctx and f"`tasks/{t['id']}/outputs/zh.html`" in ctx
        # result: the task's report stays the report.
        code, text = await javis.tool_call(main["id"], {"tool": "task", "action": "result", "id": t["id"]}, {})
        assert text.index("X 的结论") < text.index("Since then the owner asked it directly") < text.index("译好了")
        # Told once: after a main-line turn that answered, it is gone.
        await db_mod.add_message(main["id"], "user", "在吗")
        assert len(await seen()) == 1                                        # not answered yet
        await db_mod.add_message(main["id"], "assistant", "在")
        assert await seen() == []
        assert "in your tasks" not in javis_turn_context(await javis.prompt_info(main))

    @pytest.mark.asyncio
    async def test_words_added_to_javis_round_and_failures(self, env):
        o, main, t, c, seen = env
        segs = json.dumps([{"type": "steer", "content": "不要图表"},
                           {"type": "steer", "content": "Javis 的话", "sender": "typed"}])
        await db_mod.add_message(c, "user", "[来自 Javis · 主人发起]\n再写一版", source="javis_task")
        await db_mod.add_message(c, "assistant", "写好了", segments=segs)
        (r,) = await seen()
        assert r["said"] == ["不要图表"] and r["asked"] == ""
        ctx = javis_turn_context(await javis.prompt_info(main))
        assert "added while it ran: “不要图表”" in ctx and "Javis 的话" not in ctx
        await db_mod.add_message(c, "user", "再改")
        await db_mod.add_message(c, "assistant", "", error="已停止生成")
        await db_mod.add_message(c, "user", "继续")
        await db_mod.add_message(c, "assistant", "", error="模型超时")
        assert [r["outcome"] for r in await seen()] == ["failed", "stopped", ""]

    @pytest.mark.asyncio
    async def test_other_peoples_and_independent_chats_stay_out(self, env):
        o, main, t, c, seen = env
        plain = await db_mod.create_conversation("独立", o)
        await db_mod.add_message(plain["id"], "user", "q")
        await db_mod.add_message(plain["id"], "assistant", "a")
        guest = await _owner("guest")
        theirs = await db_mod.create_conversation("g", guest, javis_task_id="zzz")
        await db_mod.add_message(theirs["id"], "user", "q")
        await db_mod.add_message(theirs["id"], "assistant", "a")
        assert await seen() == []

    @pytest.mark.asyncio
    async def test_javis_rounds_and_live_tasks_are_not_noted(self, env):
        o, main, t, c, seen = env
        await javis_tasks.note_owner_round(c, {"outputs/new.md": "/x"})        # newest user row is Javis's
        assert (await javis_db.get_task(t["id"]))["files"] == ["outputs/x.md"]
        await javis_tasks.note_owner_round("nope", {"outputs/new.md": "/x"})   # never raises

    @pytest.mark.asyncio
    async def test_event_turns_leave_a_task_the_owner_took_up(self, env):
        o, main, t, c, seen = env
        await javis_tasks._finish(t, "failed", error="x")
        await db_mod.add_message(c, "user", "我来接手")
        await db_mod.add_message(c, "assistant", "好")
        await db_mod.add_message(main["id"], "user", "[任务失败]", source="event")
        code, text = await javis.tool_call(main["id"], {"tool": "task", "action": "retry", "id": t["id"]}, {})
        assert code == 2 and "taken task" in text


class TestHostWrites:
    """A host write into a workspace never follows a link the agent made."""

    def test_write_file(self, tmp_path, monkeypatch):
        from sandbox import docker_sandbox as ds
        monkeypatch.setattr(ds.config, "workspace_root", str(tmp_path / "ws"))
        root, host = tmp_path / "ws" / "c1", tmp_path / "host"
        host.mkdir()
        (host / "victim").write_text("safe")
        assert ds.write_file("c1", "tasks/ab/x.md", b"1") and (root / "tasks/ab/x.md").read_bytes() == b"1"
        assert ds.write_file("c1", "tasks/ab/x.md", b"22") and (root / "tasks/ab/x.md").read_bytes() == b"22"
        os.symlink(host, root / "link")
        assert not ds.write_file("c1", "link/x.md", b"p") and not ds.write_file("c1", "link/sub/x.md", b"p")
        # A link AS the file is replaced, its target untouched.
        os.symlink(host / "victim", root / "v")
        assert ds.write_file("c1", "v", b"new") and not (root / "v").is_symlink()
        assert (host / "victim").read_text() == "safe" and os.listdir(host) == ["victim"]
        os.mkfifo(root / "fifo")
        assert ds.write_file("c1", "fifo", b"f") and (root / "fifo").read_bytes() == b"f"
        assert not ds.write_file("c1", "tasks", b"x")                      # a directory
        for bad in ("", "../x", "/x", "a//b", "a/../b", "a\\b"):
            assert not ds.write_file("c1", bad, b"x"), bad
        assert not ds.write_file("../c", "x", b"x")
        with open(host / "victim", "rb") as f:
            assert ds.write_file("c1", "from_file", f) and (root / "from_file").read_bytes() == b"safe"
        with ds.open_file("c1", "tasks/ab/x.md") as f:
            assert f.read() == b"22"
        os.symlink(host / "victim", root / "out")
        os.mkfifo(root / "fifo2")
        for bad in ("out", "link/victim", "fifo2", "tasks", "nope", "../host/victim"):
            assert ds.open_file("c1", bad) is None, bad
        assert not [n for d in os.walk(root) for n in d[2] if n.endswith(".tmp")]


class TestConsole:
    """The Javis 后台 page (javis.md §P3.14): every task, the watches and the
    follow-ups, with the owner's controls."""

    async def _search(self, api, o, one, two, three):
        """javis.md §P3.40: title, brief, messages, result files; with a status."""
        find = lambda q, **kw: api.javis_tasks_list(view="all", q=q, current=(o, "ada"), **kw)
        await javis_db.update_task(one["id"], files=["outputs/gauss-Map.html", "outputs/map-2.html", "outputs/a_b.md"])
        c = two["conversation_id"]
        await db_mod.add_message(c, "user", "[来自 Javis · 主人发起]\n把量化讲清楚", source="javis_task")
        await db_mod.add_message(c, "assistant", "前文" * 60 + "结论：GPTQ 更省显存" + "后文" * 200)
        await db_mod.add_message(c, "user", "那 AWQ 呢")
        await db_mod.add_message(c, "assistant", "", error="x", segments='[{"content": "只在过程里的词"}]')
        page = await find("MAP")
        assert [t["title"] for t in page["tasks"]] == ["一"] and page["total"] == 1
        assert page["counts"] == {"live": 0, "done": 1, "failed": 0, "cancelled": 0}
        assert page["tasks"][0]["hit"] == {"where": "file", "text": "outputs/map-2.html", "more": 1}
        assert (await find("map", status="live"))["tasks"] == []
        (t,) = (await find("gptq"))["tasks"]
        assert t["title"] == "二" and t["hit"]["where"] == "answer" and t["hit"]["turn"] == 0
        assert "GPTQ" in t["hit"]["text"] and t["hit"]["text"].startswith("…") and len(t["hit"]["text"]) < 200
        assert (await find("AWQ"))["tasks"][0]["hit"] == {"where": "question", "text": "那 AWQ 呢", "turn": 1}
        assert (await find("量化"))["tasks"][0]["hit"]["where"] == "brief"
        # Not yet started: the brief is only in the record.
        hits = {t["title"]: t["hit"]["where"] for t in (await find("调研清楚"))["tasks"]}
        assert hits == {"一": "brief", "二": "brief", "三": "brief"}
        assert "hit" not in (await find("三"))["tasks"][0]                    # the title says it
        for none in ("只在过程里的词", "没有这个", "%", "a_b.mX", '"', "[]"):
            assert (await find(none))["total"] == 0, none
        assert (await find("a_b"))["total"] == 1 and (await find("aXb"))["total"] == 0
        assert (await find("  "))["total"] == 3 and (await find("x" * 500))["total"] == 0
        paged = await find("调研清楚", offset=1, limit=1)
        assert [t["title"] for t in paged["tasks"]] == ["二"] and paged["total"] == 3
        for t in (one, two, three):
            await db_mod.delete_turn(t["conversation_id"], 0)
        await javis_db.update_task(one["id"], files=[])

    @pytest.mark.asyncio
    async def test_strip_shows_now_page_shows_all(self, tmp_db, monkeypatch):
        from routers import javis as api
        monkeypatch.setattr(javis_tasks, "_launch", _fake_launch([]))
        monkeypatch.setattr(config, "javis_task_max_running", 1)
        o = await _owner()
        main = await javis.mainline(o)
        for title in ("一", "二", "三"):
            await _start(main["id"], title=title)
        one, two, three = (await javis_db.list_tasks(o))[::-1]
        await javis_tasks._finish(one, "done", summary="ok")
        # Ended long ago and opened: off the strip, still on the page.
        await javis_db.update_task(one["id"], finished_at="2026-01-01T00:00:00+00:00", seen_at="2026-01-01T00:00:00+00:00")
        strip = (await api.javis_tasks_list(current=(o, "ada")))["tasks"]
        assert [t["title"] for t in strip] == ["二", "三"]                  # live, oldest first
        page = await api.javis_tasks_list(view="all", current=(o, "ada"))
        assert [t["title"] for t in page["tasks"]] == ["三", "二", "一"] and page["total"] == 3
        assert page["counts"] == {"live": 2, "done": 1, "failed": 0, "cancelled": 0}
        done = await api.javis_tasks_list(view="all", status="done", current=(o, "ada"))
        assert [t["title"] for t in done["tasks"]] == ["一"] and done["total"] == 1
        paged = await api.javis_tasks_list(view="all", offset=1, limit=1, current=(o, "ada"))
        assert [t["title"] for t in paged["tasks"]] == ["二"]
        await self._search(api, o, one, two, three)
        # Unopened ended tasks stay on the strip however old.
        await javis_db.update_task(one["id"], seen_at=None)
        assert "一" in [t["title"] for t in (await api.javis_tasks_list(current=(o, "ada")))["tasks"]]

    @pytest.mark.asyncio
    async def test_owner_cancel_tells_the_main_line(self, tmp_db, monkeypatch):
        from routers import javis as api
        monkeypatch.setattr(javis_tasks, "_launch", _fake_launch([]))
        monkeypatch.setattr(config, "javis_task_max_running", 1)
        o = await _owner()
        guest = await _owner("guest")
        main = await javis.mainline(o)
        await _start(main["id"], title="跑着")
        await _start(main["id"], title="排着")
        running, queued = (await javis_db.list_tasks(o))[::-1]
        out = await api.javis_task_cancel(queued["id"], current=(o, "ada"))
        assert out["state"] == "cancelled"
        (ev,) = await javis_db.list_events(o)
        assert ev["kind"] == "cancelled" and "后台页" in javis._event_block(ev)
        cancelled = []
        monkeypatch.setattr(run_registry, "cancel_run", lambda cid: cancelled.append(cid) or True)
        assert (await api.javis_task_cancel(running["id"], current=(o, "ada")))["state"] == "stopping"
        assert cancelled == [running["conversation_id"]]
        with pytest.raises(HTTPException) as e:
            await api.javis_task_cancel(queued["id"], current=(o, "ada"))
        assert e.value.status_code == 409
        with pytest.raises(HTTPException) as e:
            await api.javis_task_cancel(running["id"], current=(guest, "guest"))
        assert e.value.status_code == 404

    @pytest.mark.asyncio
    async def test_watch_controls(self, tmp_db, monkeypatch):
        from routers import javis as api
        o = await _owner()
        guest = await _owner("guest")
        await javis_db.add_watch({"id": "w1", "owner": o, "note": "盯价", "kind": "url", "url": "https://a.test/p",
                                  "extract": {"json": "v"}, "condition": {"op": "below", "value": 5},
                                  "interval_seconds": 1800, "next_check_at": "2030-01-01T00:00:00+00:00"})
        (w,) = (await api.javis_watches(current=(o, "ada")))["watches"]
        assert w["id"] == "w1" and w["status"] == "active" and w["condition"] and "state" not in w
        assert (await api.javis_watch_pause("w1", current=(o, "ada")))["state"] == "paused"
        assert (await javis_db.get_watch("w1"))["status"] == "paused"
        assert (await api.javis_watches(current=(o, "ada")))["watches"][0]["status"] == "paused"
        assert (await javis.prompt_info(await javis.mainline(o)))["watches"] == []   # Javis sees it is gone
        with pytest.raises(HTTPException) as e:
            await api.javis_watch_pause("w1", current=(o, "ada"))
        assert e.value.status_code == 409
        assert (await api.javis_watch_resume("w1", current=(o, "ada")))["state"] == "resumed"
        w = await javis_db.get_watch("w1")
        assert w["status"] == "active" and w["next_check_at"] < "2030"           # checked right away
        with pytest.raises(HTTPException) as e:
            await api.javis_watch_delete("w1", current=(guest, "guest"))
        assert e.value.status_code == 404
        await api.javis_watch_delete("w1", current=(o, "ada"))
        assert await javis_db.get_watch("w1") is None

    @pytest.mark.asyncio
    async def test_followups(self, tmp_db):
        from routers import javis as api
        o = await _owner()
        main = await javis.mainline(o)
        await javis.tool_call(main["id"], {"tool": "later", "action": "add", "in": "2h", "note": "跟进 X"}, {})
        (f,) = (await api.javis_followups(current=(o, "ada")))["followups"]
        assert f["note"] == "跟进 X" and f["due"]
        # The owner's own scheduled task is not Javis's follow-up.
        mine = await db_mod.create_scheduled_task(o, "n", "p", {"type": "daily", "time": "08:00"},
                                                  "Asia/Shanghai", "new", True, None)
        with pytest.raises(HTTPException):
            await api.javis_followup_delete(mine["id"], current=(o, "ada"))
        await api.javis_followup_delete(f["id"], current=(o, "ada"))
        assert (await api.javis_followups(current=(o, "ada")))["followups"] == []


class TestStatusSummary:
    @pytest.mark.asyncio
    async def test_summary_counts(self, tmp_db, monkeypatch):
        from routers import javis as api
        monkeypatch.setattr(javis_tasks, "_launch", _fake_launch([]))
        o = await _owner()
        main = await javis.mainline(o)
        await _start(main["id"], title="跑")
        await _start(main["id"], title="完")
        done = (await javis_db.list_tasks(o))[0]
        await javis_tasks._finish(done, "done", summary="ok")
        await javis.tool_call(main["id"], {"tool": "later", "action": "add", "in": "2h", "note": "n"}, {})
        s = (await api.javis_status(current=(o, "ada")))["summary"]
        assert (s["tasks_running"], s["tasks_unseen"], s["followups"]) == (1, 1, 1)
        assert s["next_followup"] and s["watches_active"] == 0
