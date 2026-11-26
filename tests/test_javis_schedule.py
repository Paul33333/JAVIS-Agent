"""`dra-schedule` in Javis (javis.md §P3.20): recurring tasks are proposed as a
card (the owner confirms), one-time follow-ups stay `dra-later`. In the main
line a proposal defaults to the `javis` mode; only a turn the owner typed may
propose; the main line's system prompt is the same for typed and event turns."""

import importlib.util
import json
import os
from unittest.mock import MagicMock

import pytest
import pytest_asyncio

from agent import agent_loop as al
from agent.human_requests import HumanRequestBroker
from agent.prompts import get_system_prompt, javis_turn_context
from core import db as db_mod
from javis import javis
from tests.test_steer_and_background import _loop

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CMD = 'dra-schedule propose --name "喝水" --prompt-file task.md --daily 09:00'


@pytest_asyncio.fixture
async def tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "conversations.db"))
    await db_mod.init_db()


async def _owner(name="ada"):
    return (await db_mod.create_user(name, "x"))["id"]


def _marker(**over):
    payload = {"action": "propose", "name": "喝水", "prompt": "dra-notify 提醒先生喝水",
               "schedule": {"type": "daily", "time": "09:00"}}
    payload.update(over)
    return "__DRA_SCHEDULE__ " + json.dumps(payload, ensure_ascii=False)


def _loop_for(conv_id, monkeypatch, stderr):
    loop = _loop(MagicMock())
    loop.conversation_id = conv_id
    loop.human = HumanRequestBroker(available=True)

    async def dispatch(sbx, cmd, **kw):
        return {"exit_code": 0, "stdout": "", "stderr": stderr}
    monkeypatch.setattr(al, "dispatch_bash", dispatch)
    return loop


class TestDispatch:
    @pytest.mark.asyncio
    async def test_main_line_defaults_to_javis_mode(self, tmp_db, monkeypatch):
        conv = await javis.mainline(await _owner())
        await db_mod.add_message(conv["id"], "user", "每天 9 点提醒我喝水")   # typed: source None
        loop = _loop_for(conv["id"], monkeypatch, _marker())
        out = json.loads(await loop.execute_tool(CMD))
        assert out["exit_code"] == 0 and "尚未创建" in out["stdout"]
        assert "主线" in out["stdout"] and "空的工作区" not in out["stdout"]
        assert "选择需要的连接器" not in out["stdout"]     # javis mode ignores the task's connectors
        assert loop._take_schedule_proposal()["conversation_mode"] == "javis"

    @pytest.mark.asyncio
    async def test_explicit_mode_wins_in_the_main_line(self, tmp_db, monkeypatch):
        conv = await javis.mainline(await _owner())
        await db_mod.add_message(conv["id"], "user", "每周一汇总，单独开对话")
        loop = _loop_for(conv["id"], monkeypatch, _marker(conversation_mode="continue"))
        out = json.loads(await loop.execute_tool(CMD + " --mode continue"))
        assert out["exit_code"] == 0 and "空的工作区" in out["stdout"]
        assert loop._take_schedule_proposal()["conversation_mode"] == "continue"

    @pytest.mark.asyncio
    async def test_other_conversations_default_to_new(self, tmp_db, monkeypatch):
        o = await _owner()
        conv = await db_mod.create_conversation("独立对话", o)
        await db_mod.add_message(conv["id"], "user", "每天早上给我新闻")
        loop = _loop_for(conv["id"], monkeypatch, _marker())
        out = json.loads(await loop.execute_tool(CMD))
        assert out["exit_code"] == 0
        assert loop._take_schedule_proposal()["conversation_mode"] == "new"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("source", ["event", "javis_task", "scheduled"])
    async def test_only_a_typed_turn_may_propose(self, tmp_db, monkeypatch, source):
        """A main-line event turn (it may carry web content), a delegated
        task and a scheduled run all have no owner behind them — the broker
        alone does not say so (event turns start with one available)."""
        conv = await javis.mainline(await _owner())
        await db_mod.add_message(conv["id"], "user", "[定时提醒 · …] …", source=source)
        loop = _loop_for(conv["id"], monkeypatch, _marker())
        out = json.loads(await loop.execute_tool(CMD))
        assert out["exit_code"] == 1 and "不是用户亲自发起的" in out["stderr"]
        assert loop._take_schedule_proposal() is None


class TestCli:
    def _cli(self):
        spec = importlib.util.spec_from_file_location(
            "dra_schedule_cli_j", os.path.join(ROOT, "cli_tools", "dra_schedule.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def _payload(self, capsys):
        err = capsys.readouterr().err
        line = [ln for ln in err.splitlines() if ln.startswith("__DRA_SCHEDULE__ ")]
        return json.loads(line[0].split(" ", 1)[1]) if line else None

    def test_mode_javis_and_no_default(self, capsys, monkeypatch):
        monkeypatch.delenv("DRA_IN_SUBAGENT", raising=False)
        mod = self._cli()
        base = ["propose", "--name", "n", "--prompt", "p", "--daily", "09:00"]
        assert mod.main(base, "dra-schedule") == 0
        assert "conversation_mode" not in self._payload(capsys)     # the host picks the default
        assert mod.main(base + ["--mode", "javis"], "dra-schedule") == 0
        assert self._payload(capsys)["conversation_mode"] == "javis"
        assert mod.main(base + ["--mode", "later"], "dra-schedule") == 2


class TestPrompt:
    @pytest.mark.asyncio
    async def test_typed_and_event_turns_share_one_prompt(self, tmp_db):
        """The section is in every main-line turn (prompt cache); routers/
        research.py passes schedule_available=True for a typed turn, the
        event launcher does not pass it."""
        info = await javis.prompt_info(await javis.mainline(await _owner()))
        typed = get_system_prompt(has_history=True, javis=info, schedule_available=True)
        event = get_system_prompt(has_history=True, javis=info)
        assert typed == event
        assert "Never fake a recurring task with a chain of `dra-later`" in typed
        assert "`dra-schedule propose" in typed and "default mode is `javis`" in typed
        # Not the research version: in javis mode a fire is not an empty workspace.
        assert "in its own conversation with an empty workspace" not in typed

    @pytest.mark.asyncio
    async def test_event_turn_context_says_it_is_refused(self, tmp_db):
        info = await javis.prompt_info(await javis.mainline(await _owner()), unattended=True)
        assert "`dra-schedule` is refused in this turn" in javis_turn_context(info)
        typed = await javis.prompt_info(await javis.mainline(await _owner("p2")))
        assert "dra-schedule" not in javis_turn_context(typed)

    def test_other_conversations_keep_the_research_section(self):
        p = get_system_prompt(schedule_available=True)
        assert "in its own conversation with an empty workspace" in p
        assert "Never fake a recurring task" not in p
        assert "dra-schedule" not in get_system_prompt()


class TestList:
    def test_modes_and_own_follow_ups(self):
        """Live run 2026-11-19: a `javis` task read 每次新建对话, and Javis's
        own dra-later follow-up was listed as one of the owner's tasks."""
        from features import scheduler as sched
        base = {"schedule": {"type": "daily", "time": "09:00"}, "timezone": "Asia/Shanghai",
                "enabled": True, "prompt": "p"}
        out = sched.tasks_for_agent([
            {**base, "name": "喝水提醒", "conversation_mode": "javis"},
            {**base, "name": "早报", "conversation_mode": "new"},
            {**base, "name": "Javis 跟进：打电话", "conversation_mode": "javis", "created_by": "agent",
             "schedule": {"type": "once", "run_at": "2030-01-01T15:00"}},
        ], 20)
        assert "用户现有 2 个" in out and "「喝水提醒」" in out and "送入 Javis 主线" in out
        assert "打电话" not in out and "另有 1 条是你用 dra-later" in out
        only_own = sched.tasks_for_agent([{**base, "name": "x", "conversation_mode": "javis",
                                           "created_by": "agent"}], 20)
        assert "用户目前没有定时任务" in only_own and "dra-later list" in only_own
