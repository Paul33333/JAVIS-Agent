"""Where dra-subagent runs — config.subagent_mode ("sandbox" | "host")."""

import importlib.util
import json
import os
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent import prompts, subagent_host
from core import config
from sandbox import sandbox_manager


def _load_cli(monkeypatch, **env):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "cli_tools", "dra_subagent.py")
    spec = importlib.util.spec_from_file_location("dra_subagent_mode_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestModeResolution:
    def test_profiles_pick_their_mode(self):
        assert config.PROFILES["deepseek"].subagent_mode == "sandbox"
        assert config.PROFILES["openai"].subagent_mode == "host"
        assert set(p.subagent_mode for p in config.PROFILES.values()) <= set(config.SUBAGENT_MODES)

    def test_env_overrides_the_profile(self, monkeypatch):
        monkeypatch.setenv("DRA_SUBAGENT_MODE", "host")
        assert config._subagent_mode() == "host"
        monkeypatch.setenv("DRA_SUBAGENT_MODE", "")
        assert config._subagent_mode() == config.PROFILE.subagent_mode

    def test_unknown_mode_fails_at_boot(self, monkeypatch):
        monkeypatch.setenv("DRA_SUBAGENT_MODE", "cloud")
        with pytest.raises(ValueError, match="cloud"):
            config._subagent_mode()
        # conftest reloads config at teardown, before monkeypatch restores env
        monkeypatch.setenv("DRA_SUBAGENT_MODE", "")

    def test_model_key_reaches_the_sandbox_only_in_sandbox_mode(self, monkeypatch):
        for mode, needs in (("sandbox", True), ("host", False)):
            monkeypatch.setenv("DRA_SUBAGENT_MODE", mode)
            cfg = config.AgentConfig()
            assert (cfg.subagent_mode, cfg.sandbox_needs_model_key) == (mode, needs)
        monkeypatch.setenv("DRA_SUBAGENT_MODE", "")


class TestDispatchPassThrough:
    @pytest.mark.asyncio
    async def test_sandbox_mode_never_parses(self, monkeypatch):
        """In sandbox mode the in-sandbox CLI runs the sub-agent: the command
        reaches the shell untouched, whatever its shape."""
        monkeypatch.setattr(subagent_host.config, "subagent_mode", "sandbox")
        calls = []

        async def fake(sbx, command, timeout=600, envs=None):
            calls.append(command)
            return {"exit_code": 0, "stdout": "ok", "stderr": ""}

        monkeypatch.setattr(subagent_host, "execute_bash_async", fake)
        host = AsyncMock()
        monkeypatch.setattr(subagent_host, "run_subagent_host", host)
        cmd = 'dra-subagent a --task "t" > r1.txt & dra-subagent b --task "u" > r2.txt & wait'
        r = await subagent_host.dispatch_bash(MagicMock(), cmd, envs={"X": "1"})
        assert calls == [cmd] and r["stdout"] == "ok"
        host.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_host_mode_runs_the_subagent_on_the_backend(self, monkeypatch):
        monkeypatch.setattr(subagent_host.config, "subagent_mode", "host")
        monkeypatch.setattr(subagent_host, "execute_bash_async",
                            AsyncMock(return_value={"exit_code": 0, "stdout": "", "stderr": ""}))
        host = AsyncMock(return_value={"result": "done", "tool_calls_count": 1,
                                       "execution_time": "1s", "work_dir": "/w", "exit_code": 0})
        monkeypatch.setattr(subagent_host, "run_subagent_host", host)
        r = await subagent_host.dispatch_bash(MagicMock(), 'dra-subagent a --task "t"')
        host.assert_awaited_once()
        assert "done" in r["stdout"]


class TestHostTimeBudget:
    @pytest.mark.asyncio
    async def test_timeout_defaults_to_and_is_clamped_by_the_budget(self, monkeypatch):
        """Same budget as the in-sandbox CLI (subagent_max_timeout)."""
        from agent import agent_loop
        async def bash(sbx, command, timeout=600, envs=None):
            return {"exit_code": 0, "stdout": "", "stderr": ""}

        monkeypatch.setattr(subagent_host, "execute_bash_async", bash)
        real_time = subagent_host.time.time
        start = real_time()
        clock = iter([start, start + config.config.subagent_max_timeout + 1] + [start + 99999] * 20)
        monkeypatch.setattr(subagent_host.time, "time", lambda: next(clock))
        client = MagicMock()
        client.chat.completions.create = AsyncMock(side_effect=AssertionError("no model call expected"))
        client.with_options.return_value = client
        monkeypatch.setattr(agent_loop, "get_async_client", lambda m: client)
        sbx = MagicMock()
        sbx.files.write = MagicMock()
        res = await subagent_host.run_subagent_host(sbx, "w", "t", overall_timeout=10 ** 6)
        assert "timed out" in res["result"]


class TestInSandboxThinking:
    def test_host_hands_the_cli_its_models_spelling(self):
        raw = sandbox_manager._subagent_thinking_off()
        assert (json.loads(raw) if raw else None) == \
            config.thinking_kwargs(config.config.subagent_model_name, False).get("extra_body")

    def test_cli_uses_the_handed_spelling(self, monkeypatch):
        qwen_off = {"chat_template_kwargs": {"enable_thinking": False}}
        cli = _load_cli(monkeypatch, DRA_SUBAGENT_THINKING_OFF=json.dumps(qwen_off),
                        DRA_SUBAGENT_MODEL="some-qwen")
        assert cli._thinking_off_body("some-qwen") == qwen_off
        assert cli._compaction_thinking_off()["some-qwen"] == qwen_off

    def test_cli_falls_back_to_deepseek_without_it(self, monkeypatch):
        monkeypatch.delenv("DRA_SUBAGENT_THINKING_OFF", raising=False)
        cli = _load_cli(monkeypatch)
        assert cli._thinking_off_body("deepseek-flash") == {"thinking": {"type": "disabled"}}
        assert cli._thinking_off_body("unknown-model") is None


class TestPromptForMode:
    def test_strict_command_form_only_in_host_mode_without_bridge(self, monkeypatch):
        """The rule exists only for the parser fallback: with the bridge the
        command runs as written, so the main agent is spared it."""
        marker = "every `dra-subagent` command must be a *simple standalone command*"
        monkeypatch.setattr(prompts.config, "subagent_bridge", False)
        monkeypatch.setattr(prompts.config, "subagent_mode", "sandbox")
        assert marker not in prompts.get_system_prompt()
        monkeypatch.setattr(prompts.config, "subagent_mode", "host")
        assert marker in prompts.get_system_prompt()
        monkeypatch.setattr(prompts.config, "subagent_bridge", True)
        assert marker not in prompts.get_system_prompt()
