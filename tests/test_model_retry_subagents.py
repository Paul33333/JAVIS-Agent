"""Model-call retries in the loops that run under the main agent: the in-sandbox
sub-agent CLI, host-mode sub-agents, and computer use."""

import json
import os
import shutil
import subprocess
import sys
import time as real_time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import openai
import pytest

from agent import agent_loop, subagent_host
from core.config import config
from desktop import computer_use
from sandbox import sandbox_manager
from shared import context_compaction, model_retry
from shared.model_retry import DELAYS, RetryBudget, plan_retry, retry_call
from tests.test_computer_use import (  # noqa: F401
    _resp as _cu_resp,
    _tool_call as _cu_tool_call,
    dctx,
    mock_desktop,
)
from tests.test_subagent_host import (  # noqa: F401
    _msg,
    _resp,
    _sbx,
    _tool_call,
    fake_bash,
)
from tests.test_subagent_parallel import sub_cli  # noqa: F401

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REQUEST = httpx.Request("POST", "https://model.test/v1/chat/completions")


def _status_error(status):
    return openai.APIStatusError("boom", response=httpx.Response(status, request=REQUEST), body=None)


# ── plan_retry / retry_call ──────────────────────────────────────────────

class TestPlanRetry:
    def test_a_wait_past_the_deadline_is_final(self):
        budget = RetryBudget(300)
        assert plan_retry(budget, _status_error(503), deadline=real_time.time() + 1) is None
        assert plan_retry(RetryBudget(300), _status_error(503), deadline=real_time.time() + 100) == (
            "server_error", DELAYS[0])

    def test_permanent_is_final(self):
        assert plan_retry(RetryBudget(300), _status_error(404)) is None

    def test_no_budget_is_final(self):
        assert plan_retry(RetryBudget(0), _status_error(503)) is None


class TestRetryCall:
    @pytest.fixture
    def slept(self, monkeypatch):
        got = []
        monkeypatch.setattr(model_retry.time, "sleep", got.append)
        return got

    def test_transient_goes_again_and_is_reported(self, slept):
        plays = iter([_status_error(503), openai.APIConnectionError(request=REQUEST), "ok"])

        def call():
            item = next(plays)
            if isinstance(item, Exception):
                raise item
            return item

        reported = []
        assert retry_call(call, 300, on_retry=lambda *a: reported.append(a[:3])) == "ok"
        assert slept == [DELAYS[0], DELAYS[1]]
        assert reported == [("server_error", 1, DELAYS[0]), ("connection", 2, DELAYS[1])]

    def test_permanent_raises_at_once(self, slept):
        error = _status_error(401)
        with pytest.raises(openai.APIStatusError) as got:
            retry_call(MagicMock(side_effect=error), 300)
        assert got.value is error
        assert slept == []

    def test_the_deadline_ends_it(self, slept):
        call = MagicMock(side_effect=_status_error(503))
        with pytest.raises(openai.APIStatusError):
            retry_call(call, 300, deadline=real_time.time() + 1)
        assert call.call_count == 1
        assert slept == []


# ── Shipped into the sandbox ─────────────────────────────────────────────

class TestShipsIntoSandbox:
    def test_the_sandbox_gets_the_host_file(self):
        assert "model_retry.py" in sandbox_manager.cli_files_for_sandbox()
        assert os.path.abspath(sandbox_manager.cli_tool_path("model_retry.py")) == os.path.abspath(model_retry.__file__)

    def test_install_script_puts_it_next_to_the_cli(self):
        with open(os.path.join(ROOT, "cli_tools", "install.sh"), encoding="utf-8") as f:
            assert 'install_tool "$SCRIPT_DIR/model_retry.py" "model_retry.py"' in f.read()

    def test_imports_with_the_stdlib_alone(self, tmp_path):
        shutil.copyfile(os.path.join(ROOT, "shared", "model_retry.py"), tmp_path / "model_retry.py")
        out = subprocess.run(
            [sys.executable, "-I", "-c",
             "import sys; sys.path.insert(0, %r); import model_retry as m; "
             "assert not {'config', 'core', 'openai', 'httpx'} & set(sys.modules); "
             "print(m.retry_reason(ConnectionResetError()))" % str(tmp_path)],
            capture_output=True, text=True, cwd=str(tmp_path),
        )
        assert out.returncode == 0, out.stderr
        assert out.stdout.strip() == "connection"

    def test_both_sandbox_env_blocks_carry_the_budget(self):
        with open(os.path.join(ROOT, "sandbox", "sandbox_manager.py"), encoding="utf-8") as f:
            assert f.read().count('"DRA_SUBAGENT_RETRY_MAX_WAIT": str(config.model_retry_max_wait)') == 2

    def test_compaction_note_mark_matches(self, sub_cli):  # noqa: F811
        assert context_compaction.COMPACTION_NOTE.startswith(sub_cli.COMPACTION_NOTE_MARK)


# ── What a sub-agent that cannot finish hands back ───────────────────────

class TestFindings:
    def test_keeps_its_text_and_notes_in_order(self, sub_cli):  # noqa: F811
        note = sub_cli.COMPACTION_NOTE_MARK + " 折叠掉的发现"
        messages = [
            {"role": "system", "content": "system prompt"},
            {"role": "user", "content": "请完成以下任务"},
            {"role": "user", "content": note},
            {"role": "assistant", "content": "发现一"},
            {"role": "assistant", "content": None, "tool_calls": []},
            {"role": "tool", "content": "tool output"},
            {"role": "assistant", "content": "发现二"},
        ]
        assert sub_cli.findings_so_far(messages) == f"{note}\n\n发现一\n\n发现二"

    def test_the_newest_make_the_cut(self, sub_cli):  # noqa: F811
        messages = [{"role": "assistant", "content": "旧" * 50},
                    {"role": "assistant", "content": "新" * 50}]
        got = sub_cli.findings_so_far(messages, max_chars=60)
        assert got == "旧" * 10 + "\n\n" + "新" * 50

    def test_result_names_the_reason_and_the_work_dir(self, sub_cli):  # noqa: F811
        result = sub_cli.stopped_early_result(
            "SubAgent API error: x", [{"role": "assistant", "content": "发现"}], "/w")
        assert result.startswith("SubAgent API error: x")
        assert "/w" in result
        assert result.endswith("发现")

    def test_nothing_found_still_reads_well(self, sub_cli):  # noqa: F811
        result = sub_cli.stopped_early_result("SubAgent API error: x", [], "/w")
        assert "What it had written" not in result


# ── Host-mode sub-agents and computer use ────────────────────────────────

@pytest.fixture
def waits(monkeypatch):
    monkeypatch.setattr(config, "model_retry_max_wait", 300)
    slept = []

    async def _sleep(seconds, *a, **kw):
        slept.append(seconds)

    monkeypatch.setattr(agent_loop.asyncio, "sleep", _sleep)
    return slept


@pytest.fixture
def client(monkeypatch):
    c = MagicMock()
    c.with_options.return_value = c
    monkeypatch.setattr(agent_loop, "get_async_client", lambda m: c)
    return c


class TestCallModelWithRetries:
    @pytest.mark.asyncio
    async def test_sdk_retries_off_and_each_attempt_inside_the_budget(self, client):
        client.chat.completions.create = AsyncMock(return_value="ok")
        deadline = real_time.time() + 100
        assert await agent_loop.call_model_with_retries(client, deadline, "t", model="m") == "ok"
        kw = client.with_options.call_args.kwargs
        assert kw["max_retries"] == 0
        assert 90 < kw["timeout"].read <= 100
        assert kw["timeout"].connect == config.model_connect_timeout

    @pytest.mark.asyncio
    async def test_an_attempt_near_the_deadline_still_gets_a_floor(self, client):
        client.chat.completions.create = AsyncMock(return_value="ok")
        await agent_loop.call_model_with_retries(client, real_time.time() - 5, "t", model="m")
        assert client.with_options.call_args.kwargs["timeout"].read == 30


class TestHostSubagent:
    @pytest.mark.asyncio
    async def test_transient_failure_goes_again(self, client, fake_bash, waits):  # noqa: F811
        client.chat.completions.create = AsyncMock(side_effect=[
            _status_error(503), _resp(_msg("assistant", content="DONE"))])
        res = await subagent_host.run_subagent_host(_sbx(), "w", "task")

        assert res["result"] == "DONE"
        assert client.chat.completions.create.await_count == 2
        assert waits == [DELAYS[0]]

    @pytest.mark.asyncio
    async def test_permanent_failure_keeps_the_findings(self, client, fake_bash, waits):  # noqa: F811
        tc = _tool_call("c1", "execute_bash", json.dumps({"command": "echo hi"}))
        client.chat.completions.create = AsyncMock(side_effect=[
            _resp(_msg("assistant", content="到目前为止的发现", tool_calls=[tc])),
            _status_error(404),
        ])
        res = await subagent_host.run_subagent_host(_sbx(), "w", "task")

        assert client.chat.completions.create.await_count == 2
        assert waits == []
        assert res["result"].startswith("SubAgent API error:")
        assert "到目前为止的发现" in res["result"]
        assert res["work_dir"] in res["result"]
        assert res["exit_code"] == 0

    @pytest.mark.asyncio
    async def test_a_wait_cannot_outlast_the_budget(self, client, fake_bash, waits):  # noqa: F811
        client.chat.completions.create = AsyncMock(side_effect=_status_error(503))
        res = await subagent_host.run_subagent_host(_sbx(), "w", "task", overall_timeout=1)

        assert client.chat.completions.create.await_count == 1
        assert waits == []
        assert "SubAgent API error" in res["result"]

    @pytest.mark.asyncio
    async def test_running_out_of_time_keeps_the_findings(self, client, fake_bash, waits, monkeypatch):  # noqa: F811
        tc = _tool_call("c1", "execute_bash", json.dumps({"command": "echo hi"}))
        client.chat.completions.create = AsyncMock(side_effect=[
            _resp(_msg("assistant", content="超时前的发现", tool_calls=[tc]))])
        offset = [0.0]

        async def _bash(sbx, command, timeout=600, envs=None):
            if command == "echo hi":
                offset[0] = 1000.0
            return {"exit_code": 0, "stdout": "", "stderr": ""}

        monkeypatch.setattr(subagent_host, "execute_bash_async", _bash)
        monkeypatch.setattr(subagent_host, "time", SimpleNamespace(
            time=lambda: real_time.time() + offset[0], strftime=real_time.strftime))
        res = await subagent_host.run_subagent_host(_sbx(), "w", "task", overall_timeout=60)

        assert "timed out" in res["result"]
        assert "超时前的发现" in res["result"]

    @pytest.mark.asyncio
    async def test_failed_closing_summary_keeps_the_findings(self, client, fake_bash, waits):  # noqa: F811
        tc = _tool_call("c1", "execute_bash", json.dumps({"command": "echo hi"}))
        client.chat.completions.create = AsyncMock(side_effect=[
            _resp(_msg("assistant", content="总结前的发现", tool_calls=[tc])),
            _status_error(401),
        ])
        res = await subagent_host.run_subagent_host(_sbx(), "w", "task", max_tool_calls=1)

        assert res["result"].startswith("Error generating summary:")
        assert "总结前的发现" in res["result"]


class TestComputerUse:
    @pytest.mark.asyncio
    async def test_only_the_request_goes_again(self, client, dctx, mock_desktop, waits):  # noqa: F811
        client.chat.completions.create = AsyncMock(side_effect=[
            _cu_resp(tool_calls=[_cu_tool_call("c1", "desktop_action",
                                               {"action": "open_url", "url": "https://example.com"})]),
            _status_error(503),
            _cu_resp(tool_calls=[_cu_tool_call("c2", "desktop_action",
                                               {"action": "done", "summary": "Opened it."})]),
        ])
        res = await computer_use.run_computer_use_host(dctx, MagicMock(), "op", "open it")

        assert res["exit_code"] == 0
        assert "Opened it." in res["result"]
        assert res["tool_calls_count"] == 2  # not repeated on the desktop
        assert waits == [DELAYS[0]]
        assert sum("example.com" in c for c in mock_desktop.cmds) == 1

    @pytest.mark.asyncio
    async def test_permanent_failure_fails_the_task(self, client, dctx, mock_desktop, waits):  # noqa: F811
        client.chat.completions.create = AsyncMock(side_effect=_status_error(404))
        res = await computer_use.run_computer_use_host(dctx, MagicMock(), "op", "open it")

        assert res["exit_code"] == 1
        assert "ComputerUse API error" in res["result"]
        assert client.chat.completions.create.await_count == 1
        assert waits == []


# ── The in-sandbox CLI ───────────────────────────────────────────────────

class _Msg:
    def __init__(self, content, tool_calls=None):
        self.role, self.content, self.tool_calls = "assistant", content, tool_calls


def _cli_resp(content, tool_calls=None):
    return SimpleNamespace(choices=[SimpleNamespace(message=_Msg(content, tool_calls))], usage=None)


def _cli_tool_call():
    return SimpleNamespace(id="c1", function=SimpleNamespace(
        name="execute_bash", arguments=json.dumps({"command": "echo hi"})))


@pytest.fixture
def cli_script(sub_cli, monkeypatch, tmp_path):  # noqa: F811
    """Runs the CLI's loop against a scripted model; returns what it recorded."""
    seen = SimpleNamespace(client_kwargs=None, calls=[], slept=[])

    def install(script):
        plays = iter(script)

        class _Client:
            def __init__(self, **kw):
                seen.client_kwargs = kw
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

            def _create(self, **kw):
                seen.calls.append(kw)
                item = next(plays)
                if isinstance(item, Exception):
                    raise item
                return item

        monkeypatch.setattr(openai, "OpenAI", _Client)

    monkeypatch.setenv("DRA_SUBAGENT_API_KEY", "k")
    monkeypatch.setenv("DRA_DEADLINE", "")
    monkeypatch.setenv("DRA_SUBAGENT_RETRY_MAX_WAIT", "300")
    monkeypatch.setattr(sub_cli._mr.time, "sleep", seen.slept.append)
    monkeypatch.setattr(sub_cli, "_allocate_work_dir", lambda name: str(tmp_path))
    monkeypatch.setattr(sub_cli, "_read_todo", lambda: "")
    monkeypatch.setattr(sub_cli, "_save_subagent_log", lambda **kw: None)
    monkeypatch.setattr(sub_cli, "execute_bash_local",
                        lambda cmd, *a, **kw: {"exit_code": 0, "stdout": "out", "stderr": ""})
    seen.install = install
    return seen


class TestCli:
    def test_sdk_retries_off_and_transient_goes_again(self, sub_cli, cli_script, capsys):  # noqa: F811
        cli_script.install([_status_error(503), _cli_resp("done")])
        res = sub_cli.run_subagent("w", "task", overall_timeout=600)

        assert cli_script.client_kwargs["max_retries"] == 0
        assert res["result"] == "done"
        assert len(cli_script.calls) == 2
        assert cli_script.slept == [DELAYS[0]]
        # Each attempt is cut to what is left of the budget.
        assert all(30 <= c["timeout"] <= 600 for c in cli_script.calls)
        assert "retry 1 in 2s" in capsys.readouterr().err

    def test_permanent_failure_keeps_the_findings(self, sub_cli, cli_script):  # noqa: F811
        cli_script.install([_cli_resp("CLI 的发现", [_cli_tool_call()]), _status_error(404)])
        res = sub_cli.run_subagent("w", "task", overall_timeout=600)

        assert cli_script.slept == []
        assert res["result"].startswith("SubAgent API error:")
        assert "CLI 的发现" in res["result"]
        assert res["work_dir"] in res["result"]

    def test_budget_from_the_env(self, sub_cli, cli_script, monkeypatch):  # noqa: F811
        monkeypatch.setenv("DRA_SUBAGENT_RETRY_MAX_WAIT", "0")
        cli_script.install([_status_error(503)])
        res = sub_cli.run_subagent("w", "task", overall_timeout=600)

        assert len(cli_script.calls) == 1
        assert cli_script.slept == []
        assert "SubAgent API error" in res["result"]

    def test_failed_closing_summary_keeps_the_findings(self, sub_cli, cli_script):  # noqa: F811
        cli_script.install([_cli_resp("总结前的发现", [_cli_tool_call()]), _status_error(401)])
        res = sub_cli.run_subagent("w", "task", overall_timeout=600, max_tool_calls=1)

        assert res["result"].startswith("Error generating summary:")
        assert "总结前的发现" in res["result"]


# ── The closing round ────────────────────────────────────────────────────

MARKUP = "<tool_call>\n<function=execute_bash>\n<parameter=command>\ncat report.md\n</parameter>\n</function>\n</tool_call>"


class TestClosingRound:
    def test_request_says_the_tools_are_gone(self, sub_cli):  # noqa: F811
        text = sub_cli.closing_request("You've run out of time.")
        assert text.startswith("You've run out of time.")
        assert "Your tools are gone" in text
        assert "no tool calls" in text

    @pytest.mark.parametrize("reply", [
        MARKUP,
        "I'll save the report first.\n\n" + MARKUP,
        "<function=desktop_action>\n<parameter=action>\ndone\n</parameter>\n</function>",
    ])
    def test_tool_call_text_becomes_the_findings(self, sub_cli, reply):  # noqa: F811
        result = sub_cli.closing_result(reply, [{"role": "assistant", "content": "真实的发现"}], "/w")
        assert "closing summary failed" in result
        assert "真实的发现" in result
        assert "<function=" not in result

    @pytest.mark.parametrize("reply", [None, "", "  \n"])
    def test_an_empty_reply_becomes_the_findings(self, sub_cli, reply):  # noqa: F811
        result = sub_cli.closing_result(reply, [{"role": "assistant", "content": "真实的发现"}], "/w")
        assert "came back empty" in result
        assert "真实的发现" in result

    @pytest.mark.parametrize("reply", [
        "A real summary.",
        # A sub-agent can research this very topic.
        "Qwen writes tool calls as `<tool_call>` tags, and vLLM's parser reads them.",
    ])
    def test_a_real_summary_passes(self, sub_cli, reply):  # noqa: F811
        assert sub_cli.closing_result(reply, [], "/w") == reply

    @pytest.mark.asyncio
    async def test_host_subagent(self, client, fake_bash):  # noqa: F811
        tc = _tool_call("c1", "execute_bash", json.dumps({"command": "echo hi"}))
        client.chat.completions.create = AsyncMock(side_effect=[
            _resp(_msg("assistant", content="总结前的发现", tool_calls=[tc])),
            _resp(_msg("assistant", content=MARKUP)),
        ])
        res = await subagent_host.run_subagent_host(_sbx(), "w", "task", max_tool_calls=1)

        closing = client.chat.completions.create.call_args
        assert "Your tools are gone" in closing.kwargs["messages"][-1]["content"]
        assert "tools" not in closing.kwargs
        assert "closing summary failed" in res["result"]
        assert "总结前的发现" in res["result"]

    def test_cli(self, sub_cli, cli_script):  # noqa: F811
        cli_script.install([_cli_resp("总结前的发现", [_cli_tool_call()]), _cli_resp(MARKUP)])
        res = sub_cli.run_subagent("w", "task", overall_timeout=600, max_tool_calls=1)

        assert "Your tools are gone" in cli_script.calls[-1]["messages"][-1]["content"]
        assert "tools" not in cli_script.calls[-1]
        assert "closing summary failed" in res["result"]
        assert "总结前的发现" in res["result"]

    def test_cli_good_summary_keeps_the_time_budget_prefix(self, sub_cli, cli_script, monkeypatch):  # noqa: F811
        monkeypatch.setattr(sub_cli, "COMMAND_DEADLINE_MARGIN", 10_000)
        cli_script.install([_cli_resp("超时总结")])
        res = sub_cli.run_subagent("w", "task", overall_timeout=600)

        assert "You've run out of time." in cli_script.calls[-1]["messages"][-1]["content"]
        assert res["result"].startswith("[Sub-agent stopped at its time budget")
        assert res["result"].endswith("超时总结")

    @pytest.mark.asyncio
    async def test_computer_use(self, client, dctx, mock_desktop):  # noqa: F811
        client.chat.completions.create = AsyncMock(side_effect=[
            _cu_resp(content="已经打开页面", tool_calls=[_cu_tool_call(
                "c1", "desktop_action", {"action": "open_url", "url": "https://example.com"})]),
            _cu_resp(content=MARKUP),
        ])
        res = await computer_use.run_computer_use_host(dctx, MagicMock(), "op", "open it", max_steps=1)

        closing = client.chat.completions.create.call_args
        assert "You have used all 1 steps" in closing.kwargs["messages"][-1]["content"]
        assert "Your tools are gone" in closing.kwargs["messages"][-1]["content"]
        assert "closing summary failed" in res["result"]
        assert "已经打开页面" in res["result"]
        assert res["exit_code"] == 0

    def test_computer_use_prompt_says_what_a_step_is(self):
        assert "every desktop_action (a screenshot too) and every bash command uses one" in computer_use.CU_SYSTEM_PROMPT
        assert "/home/user/outputs/ before you run out" in computer_use.CU_SYSTEM_PROMPT

    @pytest.mark.asyncio
    async def test_main_loop_final_round_says_it_too(self, mock_sandbox_class, mock_async_openai):
        loop = agent_loop.AgentLoop(user_question="q", history=[], model_name=config.model_name, max_tool_calls=1)
        loop.search_count = 1
        assert loop._check_tool_limit()
        assert "工具已不可用" in loop.messages[-1]["content"]
        assert "不要写工具调用" in loop.messages[-1]["content"]


# ── Computer use: running out of time ────────────────────────────────────

class TestComputerUseTimeBudget:
    @pytest.mark.asyncio
    async def test_ends_with_a_summary_not_a_failure(self, client, dctx, mock_desktop, monkeypatch):  # noqa: F811
        monkeypatch.setattr(computer_use.config, "computer_use_overall_timeout", 0)
        client.chat.completions.create = AsyncMock(return_value=_cu_resp(content="已经读到 12 条"))
        res = await computer_use.run_computer_use_host(dctx, MagicMock(), "op", "task")

        closing = client.chat.completions.create.call_args.kwargs
        assert "You have run out of time." in closing["messages"][-1]["content"]
        assert "Your tools are gone" in closing["messages"][-1]["content"]
        assert "tools" not in closing
        assert res["exit_code"] == 0
        assert res["result"].startswith("[Computer-use task stopped at its time budget")
        assert res["result"].endswith("已经读到 12 条")

    @pytest.mark.asyncio
    async def test_the_summary_gets_its_own_allowance(self, client, dctx, mock_desktop, monkeypatch):  # noqa: F811
        monkeypatch.setattr(computer_use.config, "computer_use_overall_timeout", 0)
        client.chat.completions.create = AsyncMock(return_value=_cu_resp(content="总结"))
        await computer_use.run_computer_use_host(dctx, MagicMock(), "op", "task")

        read = client.with_options.call_args.kwargs["timeout"].read
        assert computer_use.CU_SUMMARY_TIMEOUT - 5 <= read <= computer_use.CU_SUMMARY_TIMEOUT

    @pytest.mark.asyncio
    async def test_a_failed_summary_still_hands_back_what_it_wrote(
            self, client, dctx, mock_desktop, monkeypatch):  # noqa: F811
        client.chat.completions.create = AsyncMock(side_effect=[
            _cu_resp(content="第一步看到的内容", tool_calls=[_cu_tool_call(
                "c1", "desktop_action", {"action": "open_url", "url": "https://example.com"})]),
            _status_error(401),
        ])
        res = await computer_use.run_computer_use_host(dctx, MagicMock(), "op", "task", max_steps=1)

        assert res["result"].startswith("Error generating summary:")
        assert "第一步看到的内容" in res["result"]

    @pytest.mark.asyncio
    async def test_files_are_handed_off_after_a_timeout(self, client, dctx, mock_desktop, monkeypatch):  # noqa: F811
        monkeypatch.setattr(computer_use.config, "computer_use_overall_timeout", 0)
        client.chat.completions.create = AsyncMock(return_value=_cu_resp(content="总结"))
        dctx.handoff_outputs = AsyncMock(return_value=["posts.md"])
        res = await computer_use.run_computer_use_host(dctx, MagicMock(), "op", "task")

        dctx.handoff_outputs.assert_awaited_once()
        assert "posts.md" in res["result"]

    @pytest.mark.asyncio
    async def test_a_wait_for_the_human_moves_the_model_call_budget_too(
            self, client, dctx, mock_desktop):  # noqa: F811
        """It moves `start`. A deadline taken before the loop stayed behind, so
        after a long wait every model call dropped to the 30 s floor."""
        client.chat.completions.create = AsyncMock(side_effect=[
            _cu_resp(tool_calls=[_cu_tool_call("c1", "desktop_action",
                                               {"action": "ask_human", "text": "请登录"})]),
            _cu_resp(tool_calls=[_cu_tool_call("c2", "desktop_action",
                                               {"action": "done", "summary": "好了"})]),
        ])
        dctx.request_human = AsyncMock(return_value=("done", 5000.0))
        await computer_use.run_computer_use_host(dctx, MagicMock(), "op", "task")

        read = client.with_options.call_args.kwargs["timeout"].read
        assert read > 5000

    @pytest.mark.asyncio
    async def test_the_desktop_is_re_armed_during_a_task(self, client, dctx, mock_desktop):  # noqa: F811
        """Only `ensure_desktop` did it before, once per task, so the idle cap
        counted from the task's start and could end it before its hand-off."""
        async def _create(**kw):
            dctx._alive_refreshed_at = 0.0  # the throttle has passed
            if client.chat.completions.create.await_count == 1:
                mock_desktop.set_timeout.reset_mock()  # whatever the task's start did
                return _cu_resp(tool_calls=[_cu_tool_call(
                    "c1", "desktop_action", {"action": "open_url", "url": "https://example.com"})])
            return _cu_resp(tool_calls=[_cu_tool_call(
                "c2", "desktop_action", {"action": "done", "summary": "好了"})])

        client.chat.completions.create = AsyncMock(side_effect=_create)
        await computer_use.run_computer_use_host(dctx, MagicMock(), "op", "task")

        mock_desktop.set_timeout.assert_called_once()  # at the step between the two rounds
