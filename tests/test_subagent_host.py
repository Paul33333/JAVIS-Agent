"""Tests for subagent_host — command parser, dispatcher, host sub-agent loop.

The parser decides which bash commands get host-side sub-agent execution vs.
the in-sandbox CLI fallback, so its fallback behavior is the safety net:
anything it doesn't understand must run in the sandbox exactly as before.
"""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent import subagent_host
from agent.markers import _command_invokes_tool
from agent.subagent_host import parse_command
from core.config import config, thinking_kwargs


@pytest.fixture(autouse=True)
def _host_mode(monkeypatch):
    """These are host sub-agent tests (subagent_mode="host"), whatever the
    deployment profile the suite runs as."""
    monkeypatch.setattr(subagent_host.config, "subagent_mode", "host")


# ── Helpers ────────────────────────────────────────────────────────────────

def _cmds(plan):
    return [c for l in plan for c in l["cmds"]]


def _lists(plan):
    return plan


# ── Parser: host-side shapes ───────────────────────────────────────────────

class TestParseHostShapes:
    def test_single_subagent(self):
        plan = parse_command('dra-subagent writer --task "write a summary"')
        assert plan is not None
        cmds = _cmds(plan)
        assert len(cmds) == 1
        assert cmds[0]["type"] == "subagent"
        assert cmds[0]["name"] == "writer"
        assert cmds[0]["task"] == "write a summary"
        assert cmds[0]["output"] == "text"
        assert cmds[0]["timeout"] is None

    def test_line_continuation_in_subagent(self):
        cmd = _cmds(parse_command('dra-subagent analyst \\\n  --task "分析市场"'))[0]
        assert (cmd["type"], cmd["name"], cmd["task"]) == ("subagent", "analyst", "分析市场")
        cmd = _cmds(parse_command('dra-subagent analyst --task "第一行\\\n第二行"'))[0]
        assert cmd["task"] == "第一行第二行"

    @pytest.mark.parametrize("cmd", [
        "dra-look a.png", 'dra-ask "Q?"', "dra-desktop click 512 360",
        'dra-computer-use a --task "t"',
    ])
    def test_marker_tools_are_plain_commands(self, cmd):
        # Only dra-subagent is host-dispatched; the marker tools run in the
        # sandbox like any command (their markers are AgentLoop's business).
        assert {c["type"] for c in _cmds(parse_command(cmd))} == {"plain"}

    def test_task_with_shell_metachars_stays_quoted(self):
        plan = parse_command('dra-subagent w --task "a; b | c & d > e"')
        assert plan is not None
        cmd = _cmds(plan)[0]
        assert cmd["type"] == "subagent"
        assert cmd["task"] == "a; b | c & d > e"

    def test_single_quotes_and_unicode(self):
        plan = parse_command("dra-subagent w --task '写一段 80 字的介绍'")
        cmd = _cmds(plan)[0]
        assert cmd["type"] == "subagent"
        assert cmd["task"] == "写一段 80 字的介绍"

    def test_all_flags_and_redirects(self):
        plan = parse_command(
            'dra-subagent w --task "t" --context "ctx" --output json '
            "--timeout 300 > /home/user/temp/r.txt 2>&1"
        )
        cmd = _cmds(plan)[0]
        assert cmd["type"] == "subagent"
        assert cmd["context"] == "ctx"
        assert cmd["output"] == "json"
        assert cmd["timeout"] == 300
        assert cmd["out_redirect"] == ("/home/user/temp/r.txt", False)
        assert cmd["err_redirect"] == ("dup1", False)

    def test_digit_before_separated_redirect_is_not_an_fd(self):
        # `--timeout 300 > f` — the 300 is an argument (space before >),
        # not an fd prefix; must not confuse the redirect parser.
        plan = parse_command('dra-subagent w --task "t" --timeout 300 > out.txt')
        cmd = _cmds(plan)[0]
        assert cmd["type"] == "subagent"
        assert cmd["timeout"] == 300
        assert cmd["out_redirect"] == ("out.txt", False)

    def test_append_redirect(self):
        plan = parse_command('dra-subagent w --task "t" >> log.txt')
        cmd = _cmds(plan)[0]
        assert cmd["out_redirect"] == ("log.txt", True)

    def test_parallel_with_wait(self):
        plan = parse_command(
            'dra-subagent a --task "x" > r1.txt & '
            'dra-subagent b --task "y" > r2.txt & '
            "wait"
        )
        assert plan is not None
        lists = _lists(plan)
        assert len(lists) == 3
        assert lists[0]["bg"] and lists[1]["bg"] and not lists[2]["bg"]
        assert lists[0]["cmds"][0]["name"] == "a"
        assert lists[1]["cmds"][0]["name"] == "b"
        assert lists[2]["cmds"][0]["type"] == "wait"

    def test_parallel_newline_separated(self):
        plan = parse_command(
            'dra-subagent a --task "x" > r1.txt &\n'
            'dra-subagent b --task "y" > r2.txt &\n'
            "wait"
        )
        assert len(_lists(plan)) == 3

    def test_parallel_redirect_dup_and_cat_followup(self):
        # exact shape of the system prompt's parallel example (+2>&1 + cat)
        plan = parse_command(
            'dra-subagent a --task "x" > r1.txt 2>&1 &\n'
            'dra-subagent b --task "y" > r2.txt 2>&1 &\n'
            "wait\n"
            "cat r1.txt r2.txt"
        )
        lists = _lists(plan)
        assert [l["bg"] for l in lists] == [True, True, False, False]
        assert lists[0]["cmds"][0]["err_redirect"] == ("dup1", False)
        assert lists[1]["cmds"][0]["err_redirect"] == ("dup1", False)
        assert lists[2]["cmds"][0]["type"] == "wait"
        assert lists[3]["cmds"][0]["raw"] == "cat r1.txt r2.txt"

    def test_mixed_plain_and_subagent(self):
        plan = parse_command(
            "sed -i 's/x/y/' TODO.md; "
            'dra-subagent w --task "t" > out 2>&1; '
            'echo "--- 子代理输出 ---"; '
            "cat out"
        )
        cmds = _cmds(plan)
        assert [c["type"] for c in cmds] == ["plain", "subagent", "plain", "plain"]
        assert cmds[0]["raw"] == "sed -i 's/x/y/' TODO.md"
        assert cmds[3]["raw"] == "cat out"

    def test_and_and_connector(self):
        plan = parse_command('sleep 5 && dra-subagent w --task "t" > f 2>&1')
        cmds = _cmds(plan)
        assert len(_lists(plan)) == 1
        assert cmds[0]["type"] == "plain"
        assert cmds[1]["type"] == "subagent"
        assert cmds[1]["connector"] == "&&"

    def test_wait_with_pid_is_plain(self):
        plan = parse_command("wait 123")
        assert _cmds(plan)[0]["type"] == "plain"

    def test_unknown_flag_falls_back_to_sandbox(self):
        # `--help` is not a supported flag → whole command runs the real CLI
        # in the sandbox (its --help works there).
        assert parse_command("dra-subagent --help") is None

    def test_plain_raw_preserves_original_quoting(self):
        plan = parse_command('echo "hello world"')
        assert _cmds(plan)[0]["raw"] == 'echo "hello world"'

    def test_env_var_in_plain_kept_for_sandbox(self):
        plan = parse_command("echo $TAVILY_API_KEYS | head -c 3")
        # pipe → whole command falls back (runs in sandbox as-is)
        assert plan is None


# ── Parser: fallback cases (must NOT be intercepted) ───────────────────────

class TestParseFallback:
    def test_pipe(self):
        assert parse_command("ls | head -3") is None

    def test_heredoc(self):
        assert parse_command("cat f << 'EOF'\nhello\nEOF") is None

    def test_command_substitution(self):
        assert parse_command("echo $(whoami)") is None

    def test_backticks(self):
        assert parse_command("echo `date`") is None

    def test_unknown_flag(self):
        assert parse_command('dra-subagent w --task "t" --bogus x') is None

    def test_missing_task(self):
        assert parse_command('dra-subagent w --context "c"') is None

    def test_unterminated_quote(self):
        assert parse_command('dra-subagent w --task "abc') is None

    def test_duplicate_stdout_redirect(self):
        assert parse_command('dra-subagent w --task "t" > a > b') is None

    def test_empty(self):
        assert parse_command("   ") is None

    def test_two_positionals(self):
        assert parse_command("dra-subagent a b --task \"t\"") is None

    def test_non_numeric_timeout(self):
        assert parse_command('dra-subagent w --task "t" --timeout fast') is None


# ── Dispatcher ─────────────────────────────────────────────────────────────

def _fake_subagent_result(name="writer", result="SUB RESULT", output="text",
                          usage=None):
    res = {
        "result": result,
        "tool_calls_count": 3,
        "execution_time": "1.23s",
        "work_dir": f"/home/user/agents/{name}_abc12345",
        "exit_code": 0,
    }
    if usage is not None:
        res["token_usage"] = usage
    return res


@pytest.fixture
def fake_bash(monkeypatch):
    """Mock execute_bash_async inside subagent_host; records calls."""
    calls = []

    async def fake(sbx, command, timeout=600, envs=None):
        calls.append({"command": command, "timeout": timeout, "envs": envs})
        return {
            "exit_code": 0,
            "stdout": f"BASH-OUT:{command}\n",
            "stderr": "",
        }

    monkeypatch.setattr(subagent_host, "execute_bash_async", fake)
    return calls


@pytest.fixture
def fake_subagent(monkeypatch):
    """Mock run_subagent_host; records calls, returns canned result."""
    calls = []

    async def fake(sbx, agent_name, task, context=None, envs=None,
                   overall_timeout=None, max_tool_calls=None, depth=0, read_only_dirs=()):
        calls.append({
            "name": agent_name, "task": task, "context": context,
            "timeout": overall_timeout, "depth": depth,
        })
        return _fake_subagent_result(name=agent_name, result=f"SUB RESULT for {task}")

    monkeypatch.setattr(subagent_host, "run_subagent_host", fake)
    return calls


def _sbx():
    sbx = MagicMock()
    sbx.files.write = MagicMock()
    return sbx


class TestDispatcher:
    @pytest.mark.asyncio
    async def test_plain_passthrough(self, fake_bash, fake_subagent):
        r = await subagent_host.dispatch_bash(_sbx(), "echo hi")
        assert fake_subagent == []
        assert len(fake_bash) == 1
        assert fake_bash[0]["command"] == "echo hi"
        assert "BASH-OUT:echo hi" in r["stdout"]
        assert r["exit_code"] == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cmd", [
        # Production incident shape: split into 5 shells, cd lost, loop broken.
        'cd /home/user/temp && for u in "a" "b"; do curl -s "x/$u" -o "$u.html"; echo "$u: $(wc -c < $u.html)"; done',
        "for f in a b; do echo $f; done",
        "if [ -f x ]; then cat x; fi",
        "cd research && ls",
        "A=1; echo $A",
        "export A=1 && python3 x.py",
        "mkdir -p out\nls out",
    ])
    async def test_command_without_intercepts_runs_whole(self, fake_bash, fake_subagent, cmd):
        # Parseable, but no dra-subagent / dra-look → one shell, original
        # string, so compound syntax and shell state (cd/vars) survive.
        await subagent_host.dispatch_bash(_sbx(), cmd)
        assert fake_subagent == []
        assert [c["command"] for c in fake_bash] == [cmd]

    @pytest.mark.asyncio
    async def test_fallback_runs_original_in_sandbox(self, fake_bash, fake_subagent):
        cmd = "ls | head -3"
        await subagent_host.dispatch_bash(_sbx(), cmd)
        assert fake_subagent == []
        assert fake_bash == [{"command": cmd, "timeout": 600, "envs": None}]

    @pytest.mark.asyncio
    async def test_fallback_subagent_logs_and_appends_hint(
            self, fake_bash, fake_subagent, caplog):
        # The exact failure shape from the 404 incident: `2>&1 | tee`.
        cmd = 'dra-subagent w --task "t" 2>&1 | tee /home/user/temp/x.txt'
        with caplog.at_level("WARNING", logger="javis"):
            r = await subagent_host.dispatch_bash(_sbx(), cmd)
        # ran in-sandbox with the original command untouched
        assert fake_subagent == []
        assert fake_bash == [{"command": cmd, "timeout": 600, "envs": None}]
        # server-side warning for diagnosis
        assert any("fell back to in-sandbox" in m for m in caplog.messages)
        # self-correcting hint for the model, on stderr only
        assert "[subagent dispatch]" in r["stderr"]
        assert "standalone simple command" in r["stderr"]
        assert "[subagent dispatch]" not in r["stdout"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cmd", [
        # The shape from the 2026-10-14 verification run: the agent rewrote its
        # TODO.md (which names the tools) via a heredoc → parse_command bailed
        # → the bare `"dra-look" in command` check appended a bogus
        # "re-run dra-look as a standalone command" note to a file write.
        "cd /home/user\ncat > TODO.md << 'EOF'\n# 任务计划\n- [x] dra-look a.png（第一次）\n"
        "dra-look b.png\ndra-subagent w --task x\ndra-desktop screenshot\n"
        "dra-computer-use a --task y\nEOF\ncat TODO.md",
        'grep -E "dra-look|dra-desktop|dra-subagent" logs/x.log | head',
        "cat notes/dra-look-notes.md | head -5",
        "echo 'next: dra-computer-use a --task y' | tee plan.txt",
        "python3 - <<EOF\nprint('dra-look x.png')\nEOF",
    ])
    async def test_mentions_are_not_fallbacks(self, fake_bash, fake_subagent, cmd, caplog):
        with caplog.at_level("WARNING", logger="javis"):
            r = await subagent_host.dispatch_bash(_sbx(), cmd)
        assert fake_bash == [{"command": cmd, "timeout": 600, "envs": None}]
        assert "dispatch]" not in r["stderr"]
        assert not any("fell back" in m for m in caplog.messages)

    @pytest.mark.parametrize("cmd,tool", [
        ("dra-look a.png | cat", "dra-look"),
        ("cd x && dra-look a.png 2>&1 | tee y", "dra-look"),
        ("cat <<EOF > f\nhi\nEOF\ndra-look a.png | cat", "dra-look"),   # after the heredoc
        ("cat <<EOF | dra-desktop screenshot\nbody\nEOF", "dra-desktop"),  # on the opener line
        ("x=$(dra-subagent w --task t)", "dra-subagent"),
        ('dra-computer-use a --task "x" 2>&1 | tee log', "dra-computer-use"),
    ])
    def test_real_invocations_still_detected(self, cmd, tool):
        assert _command_invokes_tool(cmd, tool)

    def test_here_string_is_not_a_heredoc(self):
        assert _command_invokes_tool('cat <<<"x"\ndra-look a.png | cat', "dra-look")

    @pytest.mark.asyncio
    async def test_fallback_keeps_original_stderr(self, monkeypatch, fake_subagent):
        async def fake(sbx, command, timeout=600, envs=None):
            return {"exit_code": 0, "stdout": "out\n",
                    "stderr": "SubAgent API error: Error code: 404"}
        monkeypatch.setattr(subagent_host, "execute_bash_async", fake)
        r = await subagent_host.dispatch_bash(_sbx(), 'dra-subagent w --task "t" | tee x')
        assert "SubAgent API error: Error code: 404" in r["stderr"]
        assert "[subagent dispatch]" in r["stderr"]
        assert r["stdout"] == "out\n"

    @pytest.mark.asyncio
    async def test_single_subagent_stdout(self, fake_bash, fake_subagent):
        r = await subagent_host.dispatch_bash(_sbx(), 'dra-subagent w --task "t1"')
        assert len(fake_subagent) == 1
        assert fake_bash == []
        out = r["stdout"]
        assert "=== Sub-Agent: w ===" in out
        assert "Tool calls count: 3" in out
        assert "SUB RESULT for t1" in out
        assert r["exit_code"] == 0

    @pytest.mark.asyncio
    async def test_subagent_json_output(self, fake_bash, fake_subagent):
        r = await subagent_host.dispatch_bash(
            _sbx(), 'dra-subagent w --task "t1" --output json'
        )
        data = json.loads(r["stdout"])
        assert data["result"] == "SUB RESULT for t1"
        assert data["tool_calls_count"] == 3

    @pytest.mark.asyncio
    async def test_redirect_written_to_sandbox(self, fake_bash, fake_subagent):
        sbx = _sbx()
        r = await subagent_host.dispatch_bash(
            sbx, 'dra-subagent w --task "t1" > /home/user/temp/r.txt 2>&1'
        )
        assert sbx.files.write.call_count == 1
        args = sbx.files.write.call_args
        assert args[0][0] == "/home/user/temp/r.txt"
        assert "SUB RESULT for t1" in args[0][1]
        # redirected output must NOT also appear on stdout
        assert "SUB RESULT" not in r["stdout"]

    @pytest.mark.asyncio
    async def test_append_redirect_uses_bash(self, fake_bash, fake_subagent):
        await subagent_host.dispatch_bash(
            _sbx(), 'dra-subagent w --task "t1" >> log.txt'
        )
        assert len(fake_bash) == 1
        assert "base64 -d >> log.txt" in fake_bash[0]["command"]

    @pytest.mark.asyncio
    async def test_parallel_and_wait(self, fake_bash, fake_subagent):
        sbx = _sbx()
        r = await subagent_host.dispatch_bash(
            sbx,
            'dra-subagent a --task "ta" > r1.txt & '
            'dra-subagent b --task "tb" > r2.txt & '
            "wait",
        )
        assert {c["name"] for c in fake_subagent} == {"a", "b"}
        # both redirects landed in the sandbox
        written = sorted(c.args[0] for c in sbx.files.write.call_args_list)
        assert written == ["r1.txt", "r2.txt"]
        assert r["exit_code"] == 0

    @pytest.mark.asyncio
    async def test_and_and_short_circuits_on_failure(self, fake_bash, fake_subagent):
        async def failing(sbx, command, timeout=600, envs=None):
            fake_bash.append(command)
            return {"exit_code": 1, "stdout": "", "stderr": "boom"}

        from agent import subagent_host as sh
        # swap in a failing bash
        orig = sh.execute_bash_async
        sh.execute_bash_async = failing
        try:
            r = await sh.dispatch_bash(_sbx(), 'false_cmd && dra-subagent w --task "t"')
        finally:
            sh.execute_bash_async = orig
        assert fake_subagent == []  # sub-agent skipped after failure
        assert r["exit_code"] == 1

    @pytest.mark.asyncio
    async def test_or_runs_on_failure(self, fake_bash, fake_subagent):
        from agent import subagent_host as sh
        async def failing(sbx, command, timeout=600, envs=None):
            return {"exit_code": 1, "stdout": "", "stderr": ""}

        orig = sh.execute_bash_async
        sh.execute_bash_async = failing
        try:
            r = await sh.dispatch_bash(_sbx(), 'false_cmd || dra-subagent w --task "t"')
        finally:
            sh.execute_bash_async = orig
        assert len(fake_subagent) == 1
        assert r["exit_code"] == 0  # last command (sub-agent) succeeded

    @pytest.mark.asyncio
    async def test_mixed_command_order_and_side_effects(self, fake_bash, fake_subagent):
        async def fake(sbx, command, timeout=600, envs=None):
            fake_bash.append(command)
            return {
                "exit_code": 0,
                "stdout": f"OUT[{command}]\n",
                "stderr": "",
                "workspace_files": {"a": [1, 2]},
            }

        from agent import subagent_host as sh
        orig = sh.execute_bash_async
        sh.execute_bash_async = fake
        try:
            r = await sh.dispatch_bash(
                _sbx(),
                "echo start; dra-subagent w --task 't' ; echo end",
            )
        finally:
            sh.execute_bash_async = orig
        assert [c for c in fake_bash] == ["echo start", "echo end"]
        out = r["stdout"]
        assert out.index("OUT[echo start]") < out.index("SUB RESULT for t")
        assert out.index("SUB RESULT for t") < out.index("OUT[echo end]")
        assert r["workspace_files"] == {"a": [1, 2]}

    @pytest.mark.asyncio
    async def test_subagent_file_side_effects_bubble_up(self, fake_bash, fake_subagent):
        """The workspace scan of the sub-agent's inner bash must reach the
        main agent's live tree, redirected or not. (Its deliverables need no
        relay: each inner scan feeds the turn's uploader directly.)"""
        from agent import subagent_host as sh

        async def fake_with_side(sbx, agent_name, task, context=None, envs=None,
                                 overall_timeout=None, max_tool_calls=None, depth=0, read_only_dirs=()):
            return {
                "result": "done", "tool_calls_count": 1, "execution_time": "1s",
                "work_dir": f"/home/user/agents/{agent_name}_x", "exit_code": 0,
                "workspace_files": {"outputs/paris.md": [1, 2]},
            }

        orig = sh.run_subagent_host
        sh.run_subagent_host = fake_with_side
        try:
            r = await sh.dispatch_bash(
                _sbx(),
                'dra-subagent w --task "t" > /home/user/temp/out.txt 2>&1',
            )
        finally:
            sh.run_subagent_host = orig
        assert "generated_or_edited_files_urls" not in r
        assert r["workspace_files"] == {"outputs/paris.md": [1, 2]}

    @pytest.mark.asyncio
    async def test_depth_cap_refuses(self, fake_bash, fake_subagent):
        """Past the nesting cap nothing runs — no host loop, and no fallback
        into the sandbox (where a gateway-only model 404s and the old hint
        sent the model off rewriting a command that was never the problem)."""
        from core.config import config
        r = await subagent_host.dispatch_bash(
            _sbx(), 'dra-subagent w --task "t" > /tmp/w.txt', depth=config.subagent_max_depth
        )
        assert fake_subagent == [] and fake_bash == []
        assert r["exit_code"] == 3
        assert "refused" in r["stderr"] and f"level {config.subagent_max_depth + 1}" in r["stderr"]

    @pytest.mark.asyncio
    async def test_subagent_usage_bubbles_to_dispatch_result(self, fake_bash,
                                                             fake_subagent, monkeypatch):
        """A sub-agent's model-round usage must reach the dispatch result so
        the main agent's turn total can include it."""
        from agent import subagent_host as sh

        async def fake(sbx, agent_name, task, context=None, envs=None,
                       overall_timeout=None, max_tool_calls=None, depth=0, read_only_dirs=()):
            return _fake_subagent_result(
                name=agent_name, result=f"SUB RESULT for {task}",
                usage={"prompt_tokens": 100, "completion_tokens": 10,
                       "total_tokens": 110, "cached_tokens": 40},
            )

        orig = sh.run_subagent_host
        sh.run_subagent_host = fake
        try:
            r = await sh.dispatch_bash(_sbx(), 'dra-subagent w --task "t"')
        finally:
            sh.run_subagent_host = orig
        assert r["token_usage"] == {
            "prompt_tokens": 100, "completion_tokens": 10,
            "total_tokens": 110, "cached_tokens": 40, "image_tokens": 0,
        }

    @pytest.mark.asyncio
    async def test_parallel_subagents_usage_summed(self, fake_bash, fake_subagent,
                                                   monkeypatch):
        """Parallel `& + wait` sub-agents: each folded once, summed in result."""
        from agent import subagent_host as sh

        async def fake(sbx, agent_name, task, context=None, envs=None,
                       overall_timeout=None, max_tool_calls=None, depth=0, read_only_dirs=()):
            return _fake_subagent_result(
                name=agent_name, result=f"SUB RESULT for {task}",
                usage={"prompt_tokens": 10, "completion_tokens": 1,
                       "total_tokens": 11, "cached_tokens": 0},
            )

        orig = sh.run_subagent_host
        sh.run_subagent_host = fake
        try:
            r = await sh.dispatch_bash(
                _sbx(),
                'dra-subagent a --task "ta" > r1.txt & '
                'dra-subagent b --task "tb" > r2.txt & '
                "wait",
            )
        finally:
            sh.run_subagent_host = orig
        assert r["token_usage"] == {
            "prompt_tokens": 20, "completion_tokens": 2,
            "total_tokens": 22, "cached_tokens": 0, "image_tokens": 0,
        }

    @pytest.mark.asyncio
    async def test_subagent_json_output_excludes_usage(self, fake_bash,
                                                       fake_subagent, monkeypatch):
        """--output json must keep CLI parity: token_usage is internal
        bookkeeping, never shown to the main agent as output."""
        from agent import subagent_host as sh

        async def fake(sbx, agent_name, task, context=None, envs=None,
                       overall_timeout=None, max_tool_calls=None, depth=0, read_only_dirs=()):
            return _fake_subagent_result(
                name=agent_name, result="SUB RESULT for t",
                usage={"prompt_tokens": 1, "completion_tokens": 1,
                       "total_tokens": 2, "cached_tokens": 0},
            )

        orig = sh.run_subagent_host
        sh.run_subagent_host = fake
        try:
            r = await sh.dispatch_bash(
                _sbx(), 'dra-subagent w --task "t" --output json'
            )
        finally:
            sh.run_subagent_host = orig
        data = json.loads(r["stdout"])
        assert "token_usage" not in data
        # …but the dispatcher still reported it for the turn total
        assert r["token_usage"]["total_tokens"] == 2


# ── Host sub-agent loop (LLM mocked, sandbox mocked) ───────────────────────

def _msg(role, content=None, tool_calls=None):
    m = MagicMock()
    m.role = role
    m.content = content
    m.tool_calls = tool_calls
    return m


def _tool_call(tc_id, name, args):
    tc = MagicMock()
    tc.id = tc_id
    tc.type = "function"
    tc.function.name = name
    tc.function.arguments = args
    return tc


def _resp(msg):
    r = MagicMock()
    c = MagicMock()
    c.message = msg
    r.choices = [c]
    return r


class TestRunSubagentHost:
    @pytest.mark.asyncio
    async def test_loop_with_one_tool_call(self, monkeypatch, fake_bash):
        # LLM round 1: tool call (write file), round 2: final answer
        tc = _tool_call("c1", "execute_bash", json.dumps({"command": "echo hi"}))
        responses = [
            _resp(_msg("assistant", content=None, tool_calls=[tc])),
            _resp(_msg("assistant", content="DONE")),
        ]
        create = AsyncMock(side_effect=responses)
        client = MagicMock()
        client.chat.completions.create = create

        from agent import agent_loop
        client.with_options.return_value = client
        monkeypatch.setattr(agent_loop, "get_async_client", lambda model: client)

        sbx = _sbx()
        res = await subagent_host.run_subagent_host(sbx, "w", "the task")

        assert res["result"] == "DONE"
        assert res["tool_calls_count"] == 1
        assert res["exit_code"] == 0
        assert any(c["command"] == "echo hi" for c in fake_bash)
        # mkdir + TODO read also went through the sandbox
        assert any(c["command"].startswith("mkdir -p") for c in fake_bash)
        # LLM calls carry thinking disabled
        for call in create.call_args_list:
            eb = call.kwargs.get("extra_body") or (call.args[0] if call.args else {}).get("extra_body")
            assert eb == thinking_kwargs(config.subagent_model_name, False).get("extra_body")

    @pytest.mark.asyncio
    async def test_api_error_becomes_result_string(self, monkeypatch, fake_bash):
        create = AsyncMock(side_effect=Exception("Error code: 404 - {'message': 'forbidden'}"))
        client = MagicMock()
        client.chat.completions.create = create

        from agent import agent_loop
        client.with_options.return_value = client
        monkeypatch.setattr(agent_loop, "get_async_client", lambda model: client)

        res = await subagent_host.run_subagent_host(_sbx(), "w", "task")
        assert "SubAgent API error" in res["result"]
        assert res["exit_code"] == 0  # CLI parity: error text, not an exception

    @pytest.mark.asyncio
    async def test_log_written_to_sandbox(self, monkeypatch, fake_bash):
        from agent import agent_loop
        create = AsyncMock(return_value=_resp(_msg("assistant", content="ok")))
        client = MagicMock()
        client.chat.completions.create = create
        client.with_options.return_value = client
        monkeypatch.setattr(agent_loop, "get_async_client", lambda model: client)

        sbx = _sbx()
        await subagent_host.run_subagent_host(sbx, "my_writer", "task")
        assert sbx.files.write.call_count >= 1
        log_path = sbx.files.write.call_args[0][0]
        assert log_path.startswith("/home/user/logs/subagents/")
        assert "my_writer" in log_path
        payload = json.loads(sbx.files.write.call_args[0][1])
        assert payload["agent_name"] == "my_writer"
        assert payload["result"] == "ok"

    @pytest.mark.asyncio
    async def test_loop_usage_reported_and_nested_folded(self, monkeypatch, fake_bash):
        """Each model round's usage is summed into res['token_usage'], and a
        nested dra-subagent (via inner dispatch_bash) is folded in exactly once."""
        from agent import agent_loop

        # round 1: tool call that dispatches a nested sub-agent
        tc = _tool_call("c1", "execute_bash",
                        json.dumps({"command": 'dra-subagent kid --task "inner"'}))
        r1 = _resp(_msg("assistant", content=None, tool_calls=[tc]))
        r1.usage = {"prompt_tokens": 100, "completion_tokens": 10,
                    "total_tokens": 110, "prompt_tokens_details": None}
        r2 = _resp(_msg("assistant", content="DONE"))
        r2.usage = {"prompt_tokens": 200, "completion_tokens": 20,
                    "total_tokens": 220,
                    "prompt_tokens_details": {"cached_tokens": 50}}
        create = AsyncMock(side_effect=[r1, r2])
        client = MagicMock()
        client.chat.completions.create = create
        client.with_options.return_value = client
        monkeypatch.setattr(agent_loop, "get_async_client", lambda model: client)

        # The nested sub-agent "kid" — patch run_subagent_host at depth 1.
        # It runs AFTER this test's loop has started, so patch the module
        # attribute the dispatcher calls.
        orig_run = subagent_host.run_subagent_host

        async def fake_nested(sbx, agent_name, task, context=None, envs=None,
                              overall_timeout=None, max_tool_calls=None, depth=0, read_only_dirs=()):
            assert agent_name == "kid" and depth == 1
            return _fake_subagent_result(
                name=agent_name, result="inner done",
                usage={"prompt_tokens": 7, "completion_tokens": 3,
                       "total_tokens": 10, "cached_tokens": 0},
            )

        # Only intercept the NESTED call (depth>=1); depth-0 is the real loop.
        async def routing(sbx, agent_name, task, context=None, envs=None,
                          overall_timeout=None, max_tool_calls=None, depth=0, read_only_dirs=()):
            if depth >= 1:
                return await fake_nested(sbx, agent_name, task, context, envs,
                                         overall_timeout, max_tool_calls, depth)
            return await orig_run(sbx, agent_name, task, context, envs,
                                  overall_timeout, max_tool_calls, depth)

        monkeypatch.setattr(subagent_host, "run_subagent_host", routing)

        res = await subagent_host.run_subagent_host(_sbx(), "parent", "task")

        # parent's own rounds (330) + nested kid (10) = 340 total
        assert res["token_usage"] == {
            "prompt_tokens": 307, "completion_tokens": 33,
            "total_tokens": 340, "cached_tokens": 50, "image_tokens": 0,
        }


# ── Marker protocol inside the host sub-agent loop ─────────────────────────

class TestSubagentMarkers:
    @pytest.mark.asyncio
    async def test_commands_run_marked_as_subagent(self, monkeypatch, fake_bash):
        """DRA_IN_SUBAGENT=1 makes the desktop / ask stubs refuse — only the
        main agent's loop acts on those markers (main-line contract)."""
        from agent import agent_loop
        tc = _tool_call("c1", "execute_bash", json.dumps({"command": "echo hi"}))
        create = AsyncMock(side_effect=[
            _resp(_msg("assistant", content=None, tool_calls=[tc])),
            _resp(_msg("assistant", content="DONE")),
        ])
        client = MagicMock()
        client.chat.completions.create = create
        client.with_options.return_value = client
        monkeypatch.setattr(agent_loop, "get_async_client", lambda model: client)

        await subagent_host.run_subagent_host(_sbx(), "w", "t", envs={"TZ": "Asia/Shanghai"})
        run = next(c for c in fake_bash if c["command"] == "echo hi")
        assert run["envs"] == {"TZ": "Asia/Shanghai", "DRA_IN_SUBAGENT": "1",
                               "DRA_SUBAGENT_DEPTH": "1"}

    @pytest.mark.asyncio
    async def test_look_marker_attaches_to_the_subagents_own_message(self, monkeypatch):
        from agent import agent_loop

        async def bash(sbx, command, timeout=600, envs=None):
            if command.startswith("cd charts"):
                return {"exit_code": 0, "stdout": "made\n",
                        "stderr": '__DRA_LOOK__ {"path": "/home/user/charts/a.png"}\n'}
            return {"exit_code": 0, "stdout": "", "stderr": ""}

        monkeypatch.setattr(subagent_host, "execute_bash_async", bash)
        part = {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,QUJD"}}
        attach = AsyncMock(return_value=(part, None))
        monkeypatch.setattr(subagent_host, "attach_image", attach)

        tc = _tool_call("c1", "execute_bash",
                        json.dumps({"command": "cd charts && dra-look a.png"}))
        create = AsyncMock(side_effect=[
            _resp(_msg("assistant", content=None, tool_calls=[tc])),
            _resp(_msg("assistant", content="DONE")),
        ])
        client = MagicMock()
        client.chat.completions.create = create
        client.with_options.return_value = client
        monkeypatch.setattr(agent_loop, "get_async_client", lambda model: client)

        res = await subagent_host.run_subagent_host(_sbx(), "w", "t")
        assert attach.await_args.args[1] == "/home/user/charts/a.png"
        # round 2 saw the image inside the sub-agent's tool message, marker gone
        tool_msg = next(m for m in create.call_args_list[1].kwargs["messages"]
                        if m.get("role") == "tool")
        assert tool_msg["content"][1] is part
        text = json.loads(tool_msg["content"][0]["text"])
        assert "__DRA_LOOK__" not in text["stderr"] and text["stdout"].startswith("made")
        # …and it does not bubble to the main agent
        assert "attach_images" not in res

    @pytest.mark.asyncio
    async def test_failed_look_is_explained(self, monkeypatch):
        from agent import agent_loop

        async def bash(sbx, command, timeout=600, envs=None):
            if "dra-look" in command:
                return {"exit_code": 0, "stdout": "",
                        "stderr": '__DRA_LOOK__ {"path": "/home/user/x.png"}'}
            return {"exit_code": 0, "stdout": "", "stderr": ""}

        monkeypatch.setattr(subagent_host, "execute_bash_async", bash)
        monkeypatch.setattr(subagent_host, "attach_image",
                            AsyncMock(return_value=(None, "/home/user/x.png: not a readable file")))
        tc = _tool_call("c1", "execute_bash", json.dumps({"command": "dra-look x.png"}))
        create = AsyncMock(side_effect=[
            _resp(_msg("assistant", content=None, tool_calls=[tc])),
            _resp(_msg("assistant", content="DONE")),
        ])
        client = MagicMock()
        client.chat.completions.create = create
        client.with_options.return_value = client
        monkeypatch.setattr(agent_loop, "get_async_client", lambda model: client)

        await subagent_host.run_subagent_host(_sbx(), "w", "t")
        tool_msg = next(m for m in create.call_args_list[1].kwargs["messages"]
                        if m.get("role") == "tool")
        assert "[dra-look: /home/user/x.png: not a readable file]" in \
            json.loads(tool_msg["content"])["stderr"]

    @pytest.mark.asyncio
    async def test_mixed_command_keeps_markers_for_the_main_loop(self, monkeypatch, fake_subagent):
        """`dra-subagent …; dra-look out.png`: the plan is split, the look
        piece runs in the sandbox, and its marker survives in the merged
        output — AgentLoop.execute_tool extracts it from there."""
        async def bash(sbx, command, timeout=600, envs=None):
            return {"exit_code": 0, "stdout": "",
                    "stderr": '__DRA_LOOK__ {"path": "/home/user/out.png"}\n'}

        monkeypatch.setattr(subagent_host, "execute_bash_async", bash)
        r = await subagent_host.dispatch_bash(
            _sbx(), 'dra-subagent w --task "t"; dra-look out.png')
        assert [c["name"] for c in fake_subagent] == ["w"]
        assert '__DRA_LOOK__ {"path": "/home/user/out.png"}' in r["stderr"]


# ── Command-position gate (markers._command_invokes_tool) ─────────────────

class TestCommandGate:
    def test_unicode_digit_timeout_is_rejected_not_raised(self):
        # `'²'.isdigit()` is True but int('²') raises — it used to escape
        # parse_command as a ValueError.
        assert parse_command('dra-subagent w --task "t" --timeout ²') is None

    def test_keyword_positions(self):
        for cmd in (
            'for i in 1 2; do dra-ask "Q?"; done',
            'if true; then dra-ask "Q?"; fi',
            'if false; then echo x; else dra-ask "Q?"; fi',
            'if false; then echo x; elif true; then dra-ask "Q?"; fi',
        ):
            assert _command_invokes_tool(cmd, "dra-ask") is True

    def test_ignores_arguments_and_quotes(self):
        assert _command_invokes_tool('echo dra-ask', "dra-ask") is False
        assert _command_invokes_tool('grep -E "dra-ask" log', "dra-ask") is False
