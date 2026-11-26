"""Scheduled tasks proposed from a conversation (`dra-schedule propose`): the
sandbox CLI, the main loop's gated dispatch (a card, never a task), the prompt
section, and the create endpoint's origin rules (a card creates one task)."""

import importlib.util
import json
import os
from unittest.mock import MagicMock

import pytest
import pytest_asyncio
from fastapi import HTTPException

from agent import agent_loop as al
from agent.human_requests import HumanRequestBroker
from agent.prompts import get_system_prompt
from core import config as _config, db as db_mod
from features import scheduler as sched
from tests.test_steer_and_background import _loop

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _cli():
    spec = importlib.util.spec_from_file_location(
        "dra_schedule_cli", os.path.join(ROOT, "cli_tools", "dra_schedule.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _marker(capsys):
    err = capsys.readouterr().err
    line = [ln for ln in err.splitlines() if ln.startswith("__DRA_SCHEDULE__ ")]
    return json.loads(line[0].split(" ", 1)[1]) if line else None


@pytest_asyncio.fixture(autouse=True)
async def _own_db(tmp_path, monkeypatch):
    """Javis: the dispatch reads the turn's user row (only a typed turn may
    propose), so every test gets its own DB — never the checkout's real
    conversations.db."""
    monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "conversations.db"))
    await db_mod.init_db()


# ── CLI ──────────────────────────────────────────────────────────────────

class TestCli:
    @pytest.mark.parametrize("when,expected", [
        (["--daily", "9:00"], {"type": "daily", "time": "09:00"}),
        (["--weekly", "weekdays@08:30"], {"type": "weekly", "days": [0, 1, 2, 3, 4], "time": "08:30"}),
        (["--weekly", "thu,mon@09:00"], {"type": "weekly", "days": [0, 3], "time": "09:00"}),
        (["--monthly", "31@07:00"], {"type": "monthly", "day": 31, "time": "07:00"}),
        (["--once", "2030-01-02T15:00"], {"type": "once", "run_at": "2030-01-02T15:00"}),
        (["--every", "6h"], {"type": "interval", "hours": 6}),
        (["--every", "2d"], {"type": "interval", "hours": 48}),
    ])
    def test_schedules(self, capsys, monkeypatch, when, expected):
        monkeypatch.delenv("DRA_IN_SUBAGENT", raising=False)
        mod = _cli()
        assert mod.main(["propose", "--name", " 早报 ", "--prompt", "总结新闻", *when], "dra-schedule") == 0
        m = _marker(capsys)
        assert m == {"action": "propose", "name": "早报", "prompt": "总结新闻",
                     "schedule": expected}

    def test_prompt_file_mode_timezone(self, capsys, monkeypatch, tmp_path):
        monkeypatch.delenv("DRA_IN_SUBAGENT", raising=False)
        f = tmp_path / "task.md"
        f.write_text("  每天汇总 X 的新闻\n只要新内容  \n", encoding="utf-8")
        assert _cli().main(["propose", "--name", "n", "--prompt-file", str(f), "--daily", "08:00",
                            "--mode", "continue", "--timezone", "Europe/Berlin"], "dra-schedule") == 0
        m = _marker(capsys)
        assert m["prompt"] == "每天汇总 X 的新闻\n只要新内容"
        assert m["conversation_mode"] == "continue" and m["timezone"] == "Europe/Berlin"

    @pytest.mark.parametrize("argv", [
        [],
        ["create", "--name", "n"],
        ["propose", "--prompt", "p", "--daily", "08:00"],                       # no name
        ["propose", "--name", "n", "--daily", "08:00"],                         # no prompt
        ["propose", "--name", "n", "--prompt", "p"],                            # no schedule
        ["propose", "--name", "n", "--prompt", "p", "--daily", "08:00", "--every", "6h"],
        ["propose", "--name", "n", "--prompt", "p", "--daily", "25:00"],
        ["propose", "--name", "n", "--prompt", "p", "--weekly", "funday@09:00"],
        ["propose", "--name", "n", "--prompt", "p", "--weekly", "mon"],
        ["propose", "--name", "n", "--prompt", "p", "--monthly", "32@09:00"],
        ["propose", "--name", "n", "--prompt", "p", "--daily", "08:00", "--mode", "x"],
        ["propose", "--name", "n", "--prompt-file", "/nonexistent/f", "--daily", "08:00"],
        ["propose", "--name", "n", "--prompt", "p", "--daily"],
    ])
    def test_bad_usage(self, capsys, monkeypatch, argv):
        monkeypatch.delenv("DRA_IN_SUBAGENT", raising=False)
        assert _cli().main(argv, "dra-schedule") == 2
        assert _marker(capsys) is None

    def test_refused_in_a_subagent(self, capsys, monkeypatch):
        monkeypatch.setenv("DRA_IN_SUBAGENT", "1")
        assert _cli().main(["propose", "--name", "n", "--prompt", "p", "--daily", "08:00"], "dra-schedule") == 2
        assert _marker(capsys) is None


# ── Main loop dispatch ───────────────────────────────────────────────────

def _proposal_loop(available=True):
    loop = _loop(MagicMock())
    loop.conversation_id = "c1"
    loop.human = HumanRequestBroker(available=available)
    return loop


def _stderr_marker(**over):
    payload = {"action": "propose", "name": "早报", "prompt": "总结今天的 AI 新闻",
               "schedule": {"type": "daily", "time": "09:00"}, "conversation_mode": "new"}
    payload.update(over)
    return "__DRA_SCHEDULE__ " + json.dumps(payload, ensure_ascii=False)


def _dispatching(monkeypatch, stdout="", stderr=""):
    async def dispatch(sbx, cmd, **kw):
        return {"exit_code": 0, "stdout": stdout, "stderr": stderr}
    monkeypatch.setattr(al, "dispatch_bash", dispatch)


CMD = 'dra-schedule propose --name "早报" --prompt-file task.md --daily 09:00'


class TestDispatch:
    @pytest.mark.asyncio
    async def test_proposal_becomes_a_card_not_a_task(self, monkeypatch):
        loop = _proposal_loop()
        _dispatching(monkeypatch, stderr=_stderr_marker())
        out = json.loads(await loop.execute_tool(CMD))
        assert out["exit_code"] == 0
        assert "尚未创建" in out["stdout"] and "__DRA_SCHEDULE__" not in out["stdout"] + out["stderr"]
        assert "下方" in out["stdout"]   # the card sits under the answer (live run: the model said 上方)
        # DeepSeek live run: a baseline left in this workspace, a memory note
        # about a task that did not exist yet.
        assert "空的工作区" in out["stdout"] and "记忆" in out["stdout"]
        p = loop._take_schedule_proposal()
        assert p["name"] == "早报" and p["schedule"] == {"type": "daily", "time": "09:00"}
        assert len(p["id"]) == 32 and "timezone" not in p
        assert loop._take_schedule_proposal() is None   # taken once

    @pytest.mark.asyncio
    async def test_interval_anchor_is_left_to_the_save(self, monkeypatch):
        loop = _proposal_loop()
        _dispatching(monkeypatch, stderr=_stderr_marker(schedule={"type": "interval", "hours": 6},
                                                        timezone="Europe/Berlin"))
        out = json.loads(await loop.execute_tool(CMD.replace("--daily 09:00", "--every 6h")))
        assert out["exit_code"] == 0 and "Europe/Berlin" in out["stdout"]
        p = loop._take_schedule_proposal()
        assert p["schedule"] == {"type": "interval", "hours": 6} and p["timezone"] == "Europe/Berlin"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("over", [
        {"schedule": {"type": "once", "run_at": "2020-01-01T08:00"}},   # in the past
        {"schedule": {"type": "interval", "hours": 0}},
        {"timezone": "Nowhere/X"},
        {"prompt": "x" * (_config.config.scheduled_prompt_max_chars + 1)},
        {"name": "   "},
        {"action": "create"},
    ])
    async def test_invalid_proposals_are_rejected(self, monkeypatch, over):
        loop = _proposal_loop()
        _dispatching(monkeypatch, stderr=_stderr_marker(**over))
        out = json.loads(await loop.execute_tool(CMD))
        assert out["exit_code"] == 2 and "dra-schedule" in out["stderr"]
        assert loop._take_schedule_proposal() is None

    @pytest.mark.asyncio
    async def test_nobody_watching_means_no_card(self, monkeypatch):
        """A scheduled fire (or an API call) has no available broker: a task
        must not breed tasks, and nobody could confirm the card."""
        loop = _proposal_loop(available=False)
        _dispatching(monkeypatch, stderr=_stderr_marker())
        out = json.loads(await loop.execute_tool(CMD))
        assert out["exit_code"] == 1 and "不能使用定时任务" in out["stderr"]
        assert loop._take_schedule_proposal() is None

    @pytest.mark.asyncio
    async def test_compound_command_is_refused(self, monkeypatch):
        loop = _proposal_loop()
        _dispatching(monkeypatch, stderr=_stderr_marker())
        out = json.loads(await loop.execute_tool(CMD + " && echo done"))
        assert out["exit_code"] == 2 and "standalone" in out["stderr"]
        assert loop._take_schedule_proposal() is None

    @pytest.mark.asyncio
    async def test_a_cd_prefix_is_fine(self, monkeypatch):
        """DeepSeek wrote `cd /home/user && dra-schedule …` on both live runs
        and lost a round to the refusal; `cd` prints nothing, so it is safe."""
        loop = _proposal_loop()
        _dispatching(monkeypatch, stderr=_stderr_marker())
        out = json.loads(await loop.execute_tool("cd /home/user && " + CMD))
        assert out["exit_code"] == 0 and loop._take_schedule_proposal()

    @pytest.mark.parametrize("cmd,ok", [
        ('cd "/home/my dir" && dra-schedule propose', True),
        ("cd /x && cd /y && dra-schedule propose", False),
        ("cd $(pwd) && dra-schedule propose", False),
        ("cat page.html && dra-schedule propose", False),
        ("cd /x; dra-schedule propose", False),
    ])
    def test_only_a_single_cd_prefix(self, cmd, ok):
        from agent.markers import command_is_standalone
        assert command_is_standalone(cmd, "dra-schedule", allow_cd=True)[0] is ok
        # dra-ask / dra-agents keep the strict form.
        assert command_is_standalone(cmd.replace("dra-schedule propose", "dra-ask q"), "dra-ask")[0] is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cmd", ["cat page.html", "echo 'dra-schedule propose'",
                                     'dra-subagent x --task "plan a daily brief"'])
    async def test_forged_or_nested_marker_is_not_dispatched(self, monkeypatch, cmd):
        """The marker is sandbox output: a fetched page, a quoted mention or
        a sub-agent's output must not put a card in front of the user."""
        loop = _proposal_loop()
        _dispatching(monkeypatch, stdout=_stderr_marker())
        await loop.execute_tool(cmd)
        assert loop._take_schedule_proposal() is None

    @pytest.mark.asyncio
    async def test_secrets_in_the_prompt_are_redacted(self, monkeypatch):
        loop = _proposal_loop()
        secret = "sk-test-" + "a" * 32
        monkeypatch.setattr(al, "redact_secrets", lambda s: s.replace(secret, "[REDACTED]"))
        _dispatching(monkeypatch, stderr=_stderr_marker(prompt=f"use {secret}"))
        await loop.execute_tool(CMD)
        assert loop._take_schedule_proposal()["prompt"] == "use [REDACTED]"


class TestPrompt:
    def test_section_only_where_a_user_can_confirm(self):
        on = get_system_prompt(schedule_available=True)
        assert "dra-schedule propose" in on and "## Scheduled Tasks (dra-schedule)" in on
        assert "empty workspace" in on and "don't record it in memory" in on
        assert "dra-schedule" not in get_system_prompt()
        # A scheduled fire never advertises it.
        assert "dra-schedule" not in get_system_prompt(scheduled_task={"name": "x"})


# ── Create endpoint: origin ──────────────────────────────────────────────

@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "conversations.db"))
    await db_mod.init_db()
    from routers import tasks as mod
    s = sched.TaskScheduler(mod._launch_scheduled_turn)
    sched.set_scheduler(s)
    a = await db_mod.create_user("a", "x")
    b = await db_mod.create_user("b", "x")
    yield mod, (a["id"], "a"), (b["id"], "b")
    sched.set_scheduler(None)


def _body(mod, conv_id, proposal_id="ab" * 16):
    return mod.ScheduledTaskCreate(name="早报", prompt="今天的新闻",
                                   schedule={"type": "daily", "time": "08:00"},
                                   origin_conversation_id=conv_id, origin_proposal_id=proposal_id)


class TestOrigin:
    @pytest.mark.asyncio
    async def test_card_creates_one_task_linked_back(self, env):
        mod, a, b = env
        conv = await db_mod.create_conversation("c", user_id=a[0])
        task = (await mod.create_scheduled_task_endpoint(_body(mod, conv["id"]), a))["task"]
        assert task["origin_conversation_id"] == conv["id"]
        assert task["origin_proposal_id"] == "ab" * 16
        with pytest.raises(HTTPException) as ei:      # double click / second tab
            await mod.create_scheduled_task_endpoint(_body(mod, conv["id"]), a)
        assert ei.value.status_code == 409
        # Deleting the conversation keeps the task, unlinked.
        await db_mod.delete_conversation(conv["id"])
        kept = await db_mod.get_scheduled_task(task["id"])
        assert kept and kept["origin_conversation_id"] is None

    @pytest.mark.asyncio
    async def test_foreign_conversation_or_bad_id(self, env):
        mod, a, b = env
        conv = await db_mod.create_conversation("c", user_id=a[0])
        with pytest.raises(HTTPException) as ei:
            await mod.create_scheduled_task_endpoint(_body(mod, conv["id"]), b)
        assert ei.value.status_code == 404
        for body in (_body(mod, conv["id"], proposal_id="../x"),
                     _body(mod, None),
                     _body(mod, conv["id"], proposal_id=None)):
            with pytest.raises(HTTPException) as ei:
                await mod.create_scheduled_task_endpoint(body, a)
            assert ei.value.status_code == 400

    @pytest.mark.asyncio
    async def test_plain_create_has_no_origin(self, env):
        mod, a, b = env
        body = mod.ScheduledTaskCreate(name="n", prompt="p", schedule={"type": "daily", "time": "08:00"})
        task = (await mod.create_scheduled_task_endpoint(body, a))["task"]
        assert task["origin_conversation_id"] is None and task["origin_proposal_id"] is None


def test_share_page_leaves_the_proposal_out():
    """The /share whitelist (_SEGMENT_FIELDS) keeps the card private."""
    from routers.shares import _public_segment
    seg = {"type": "tool_resp", "content": "{}", "toolIndex": 0, "startTime": 1,
           "scheduleProposal": {"id": "ab" * 16, "name": "n", "prompt": "secret plan"}}
    assert "scheduleProposal" not in _public_segment(seg)


# ── Phase 2: dra-schedule list ───────────────────────────────────────────

def test_cli_list(capsys, monkeypatch):
    monkeypatch.delenv("DRA_IN_SUBAGENT", raising=False)
    mod = _cli()
    assert mod.main(["list"], "dra-schedule") == 0
    assert _marker(capsys) == {"action": "list"}
    assert mod.main(["list", "--all"], "dra-schedule") == 2


def test_describe_schedule_matches_the_ui_wording():
    d = sched.describe_schedule
    assert d({"type": "weekly", "days": [4, 2, 0, 1, 3], "time": "09:00"}) == "工作日 09:00"
    assert d({"type": "weekly", "days": [0, 3], "time": "08:00"}) == "每周一、四 08:00"
    assert d({"type": "weekly", "days": [5, 6], "time": "10:00"}) == "周末 10:00"
    assert d({"type": "once", "run_at": "2026-12-01T15:00"}) == "仅一次 · 12月1日 15:00"
    assert d({"type": "interval", "hours": 48}) == "每 2 天"
    assert d({"type": "interval", "hours": 6}) == "每 6 小时"
    assert d({"type": "monthly", "day": 1, "time": "07:00"}) == "每月 1 日 07:00"


class TestList:
    @pytest_asyncio.fixture
    async def tmp_db(self, tmp_path, monkeypatch):
        monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "conversations.db"))
        await db_mod.init_db()

    async def _list(self, monkeypatch, conv_id, available=True):
        loop = _proposal_loop(available=available)
        loop.conversation_id = conv_id
        _dispatching(monkeypatch, stderr='__DRA_SCHEDULE__ {"action": "list"}')
        return json.loads(await loop.execute_tool("dra-schedule list"))

    @pytest.mark.asyncio
    async def test_lists_only_the_owners_tasks(self, tmp_db, monkeypatch):
        a = await db_mod.create_user("a", "x")
        b = await db_mod.create_user("b", "x")
        conv = await db_mod.create_conversation("c", user_id=a["id"])
        await db_mod.create_scheduled_task(
            a["id"], "AI 早报", "汇总 AI 新闻 " + "细节" * 200,
            {"type": "weekly", "days": [0, 1, 2, 3, 4], "time": "09:00"},
            "Asia/Shanghai", "new", True, "2030-01-07T01:00:00+00:00")
        await db_mod.create_scheduled_task(
            a["id"], "芯片周报", "跟踪出口管制", {"type": "weekly", "days": [0], "time": "08:00"},
            "Asia/Shanghai", "continue", False, None)
        await db_mod.create_scheduled_task(
            b["id"], "别人的任务", "secret", {"type": "daily", "time": "08:00"},
            "Asia/Shanghai", "new", True, None)
        out = await self._list(monkeypatch, conv["id"])
        text = out["stdout"]
        assert out["exit_code"] == 0 and "现有 2 个" in text
        assert "「AI 早报」 — 工作日 09:00 (Asia/Shanghai) · 每次新建对话 · 已启用 · 下次 2030-01-07 09:00" in text
        assert "「芯片周报」" in text and "延续同一对话" in text and "已暂停" in text
        assert "别人的任务" not in text and "secret" not in text
        assert "…" in text and len(text) < 2000            # prompts are cut

    @pytest.mark.asyncio
    async def test_ownerless_conversation_never_sees_everyones(self, tmp_db, monkeypatch):
        a = await db_mod.create_user("a", "x")
        await db_mod.create_scheduled_task(
            a["id"], "a 的任务", "p", {"type": "daily", "time": "08:00"}, "Asia/Shanghai", "new", True, None)
        conv = await db_mod.create_conversation("api conv", user_id=None)
        out = await self._list(monkeypatch, conv["id"])
        assert "没有定时任务" in out["stdout"] and "a 的任务" not in out["stdout"]

    @pytest.mark.asyncio
    async def test_not_in_an_unattended_run(self, tmp_db, monkeypatch):
        a = await db_mod.create_user("a", "x")
        conv = await db_mod.create_conversation("c", user_id=a["id"])
        out = await self._list(monkeypatch, conv["id"], available=False)
        assert out["exit_code"] == 1 and "不能使用定时任务" in out["stderr"]
