"""Tests for config.py — AgentConfig loading and model resolution."""

import importlib
import os

from core import config


class TestAgentConfig:
    def test_default_values(self):
        cfg = config.AgentConfig()
        assert cfg.model_name == config.PROFILE.models[0]
        assert cfg.subagent_model_name == config.PROFILE.models[0]
        # A cost/runaway guard, not the context guard — compaction covers the
        # window, and GUI steps each cost a round.
        assert cfg.max_tool_calls == 250
        assert cfg.sandbox_timeout == 180 * 60
        assert cfg.subagent_max_tool_calls == 150
        assert cfg.request_timeout == 1800

    def test_host_connection_outlasts_the_subagent_budget(self):
        """The clock is only checked between rounds: past the last check a
        sub-agent can still run a model call, a command and its summary. If the
        host hangs up first, the whole command's output is lost."""
        cfg = config.AgentConfig()
        assert cfg.bash_timeout_subagent - cfg.subagent_max_timeout >= 900

    def test_sandbox_cli_defaults_match_the_host(self):
        """Env vars carry these into the sandbox; the fallbacks must not drift."""
        cfg = config.AgentConfig()
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                               "cli_tools", "dra_subagent.py"), encoding="utf-8") as f:
            cli = f.read()
        assert f'"DRA_SUBAGENT_MAX_TIMEOUT", "{cfg.subagent_max_timeout}"' in cli
        assert f'"DRA_SUBAGENT_MAX_TOOLS", default="{cfg.subagent_max_tool_calls}"' in cli

    def test_context_window_is_keyed_by_the_model_constant(self):
        """The window must follow the model constant: DeepSeek has renamed its
        vision model twice, and a rename silently falling back to the
        conservative default would compact the whole app at 131k."""
        cfg = config.AgentConfig()
        assert cfg.context_window_tokens[config.DEEPSEEK_VISION_MODEL] == 1_000_000
        assert cfg.context_window_default < 1_000_000
        # The compaction knobs the shared module reads must all exist.
        for knob in ("context_compact_ratio", "context_keep_recent_rounds",
                     "context_tail_budget_ratio", "context_compact_min_gain_tokens",
                     "context_compact_summary_max_tokens", "context_max_compactions"):
            assert getattr(cfg, knob) is not None, knob

    def test_offered_models_are_the_profiles(self):
        # Native vision is a hard requirement (uploads are injected as image
        # parts, dra-look shows sandbox files) — a text-only model would
        # silently drop images, so every offered model must see.
        cfg = config.AgentConfig()
        assert cfg.models_list == list(config.PROFILE.models)
        assert cfg.model_name in cfg.models_list
        assert cfg.subagent_model_name in cfg.models_list
        assert set(cfg.models_list) <= config.VISION_MODELS

    def test_models_key_maps_each_model(self):
        cfg = config.AgentConfig()
        for model in cfg.models_list:
            assert model in cfg.models_key, f"{model} missing from models_key"

    def test_reasoning_efforts_are_per_model(self, effort_model):
        assert config.reasoning_efforts(effort_model) == ("low", "medium", "xhigh")
        assert config.default_reasoning_effort(effort_model) == "medium"
        assert config.reasoning_efforts(config.DEEPSEEK_VISION_MODEL) == ()
        assert config.default_reasoning_effort(config.DEEPSEEK_VISION_MODEL) is None

    def test_models_api_maps_each_model(self):
        cfg = config.AgentConfig()
        for model in cfg.models_list:
            assert model in cfg.models_api, f"{model} missing from models_api"
            assert cfg.models_api[model].startswith("https://"), f"{model} has invalid base_url"

    def test_e2b_keys_parsed_from_env(self, monkeypatch):
        monkeypatch.setenv("e2b_api_keys", "key1,key2,key3")
        importlib.reload(config)
        cfg = config.AgentConfig()
        assert len(cfg.e2b_api_keys) == 3
        assert cfg.e2b_api_keys[0] == "key1"

    def test_tavily_keys_parsed_from_env(self, monkeypatch):
        monkeypatch.setenv("TAVILY_API_KEYS", "tvly-a,tvly-b")
        importlib.reload(config)
        cfg = config.AgentConfig()
        assert len(cfg.tavily_api_keys) == 2

    def test_api_keys_parsed_from_env(self, monkeypatch):
        monkeypatch.setenv("DRA_API_KEYS", "secret1,secret2")
        importlib.reload(config)
        cfg = config.AgentConfig()
        assert len(cfg.API_KEYS) == 2

    def test_api_keys_are_off_by_default_and_the_old_variable_is_dead(self, monkeypatch):
        # The old one was built into the web bundle: a key that leaked there
        # must not work just because it is still in someone's .env.
        monkeypatch.delenv("DRA_API_KEYS", raising=False)
        monkeypatch.setenv("API_KEYS", "leaked")
        importlib.reload(config)
        assert config.AgentConfig().API_KEYS == []

    def test_empty_env_vars_graceful(self, monkeypatch):
        monkeypatch.setenv("e2b_api_keys", "")
        monkeypatch.setenv("TAVILY_API_KEYS", "")
        importlib.reload(config)
        cfg = config.AgentConfig()
        assert cfg.e2b_api_keys == []
        assert cfg.tavily_api_keys == []

    def test_cloud_disabled_when_no_credentials(self):
        cfg = config.AgentConfig()
        cfg.aliyun_AccessKey_ID = ""
        cfg.aliyun_AccessKey_Secret = ""
        # Import the check function
        from sandbox.sandbox_manager import _cloud_enabled
        assert _cloud_enabled() is False


class TestToolDefinition:
    def test_tools_are_bash_and_edit_file(self):
        names = [t["function"]["name"] for t in config.TOOLS_DEFINITION]
        assert names == ["execute_bash", "edit_file"]

    def test_edit_file_schema(self):
        fn = config.TOOLS_DEFINITION[1]["function"]
        params = fn["parameters"]
        assert params["required"] == ["action", "path"]
        assert params["properties"]["action"]["enum"] == ["view", "create", "str_replace", "insert"]
        # display_command / _partial_edit_args read the string fields in
        # schema order — keep the two lists together.
        from agent.agent_loop import _EDIT_STRING_FIELDS
        strings = [k for k, v in params["properties"].items() if v.get("type") == "string"]
        assert tuple(strings) == _EDIT_STRING_FIELDS

    def test_execute_bash_has_command_param(self):
        params = config.TOOLS_DEFINITION[0]["function"]["parameters"]
        assert "command" in params["properties"]
        assert "command" in params["required"]


class TestModelRegistry:
    def test_model_constants(self):
        assert config.DEEPSEEK_VISION_MODEL == "deepseek-flash"

    def test_every_profile_offers_registered_models(self):
        for name, profile in config.PROFILES.items():
            assert profile.models, name
            # "openai" is described by the environment, and only when it is the one in use.
            if name != "openai" or config.MODEL_PROFILE == "openai":
                assert all(m in config.MODEL_SPECS for m in profile.models), name
        assert config.PROFILES["deepseek"].models == (config.DEEPSEEK_VISION_MODEL,)

    def test_all_registered_models_think_and_see(self):
        assert config.THINKING_MODELS == set(config.MODEL_SPECS)
        assert config.VISION_MODELS == set(config.MODEL_SPECS)

    def test_unknown_profile_fails_at_boot(self, monkeypatch):
        import pytest
        monkeypatch.setenv("DRA_MODEL_PROFILE", "deepseak")
        with pytest.raises(ValueError, match="deepseak"):
            config._profile_name()
        monkeypatch.setenv("DRA_MODEL_PROFILE", "")
        assert config._profile_name() == "deepseek"

    def test_profile_budgets_reach_agent_config(self):
        cfg = config.AgentConfig()
        assert cfg.vision_image_total_b64_max_bytes == config.PROFILE.vision_total_b64_max_bytes
        assert cfg.computer_use_max_tokens == config.PROFILE.computer_use_max_tokens
        assert cfg.scheduled_history_max_messages == config.PROFILE.scheduled_history_max_messages
        assert cfg.scheduled_history_max_chars == config.PROFILE.scheduled_history_max_chars
        for m, spec in config.MODEL_SPECS.items():
            assert cfg.context_window_tokens[m] == spec.context_window


class TestThinkingKwargs:
    def test_deepseek_spelling(self):
        m = config.DEEPSEEK_VISION_MODEL
        assert config.thinking_kwargs(m, True) == {"extra_body": {"thinking": {"type": "enabled"}}}
        assert config.thinking_kwargs(m, False) == {"extra_body": {"thinking": {"type": "disabled"}}}
        # no reasoning_effort knob: an effort is dropped, never sent
        assert "reasoning_effort" not in config.thinking_kwargs(m, True, "xhigh")

    def test_qwen_spelling_is_explicit_both_ways(self, effort_model):
        m = effort_model
        on = config.thinking_kwargs(m, True, "xhigh")
        assert on == {"extra_body": {"chat_template_kwargs": {"enable_thinking": True}},
                      "reasoning_effort": "xhigh"}
        # such servers default to thinking ON, so off must be spelled out
        assert config.thinking_kwargs(m, False, "xhigh") == {
            "extra_body": {"chat_template_kwargs": {"enable_thinking": False}}}

    def test_unknown_effort_and_model_are_dropped(self, effort_model):
        assert "reasoning_effort" not in config.thinking_kwargs(effort_model, True, "max")
        assert config.thinking_kwargs("some-other-model", True, "low") == {}

    def test_compaction_gets_every_models_thinking_off(self):
        from shared import context_compaction as cc
        for m in config.MODEL_SPECS:
            assert cc.SETTINGS.thinking_off_extra_body.get(m) == config.thinking_kwargs(m, False).get("extra_body")


class TestHumanAskConfig:
    def test_defaults(self):
        cfg = config.AgentConfig()
        assert cfg.human_ask_enabled is True
        assert cfg.human_ask_timeout == 300
        assert cfg.human_ask_timeout_min == 5
        assert cfg.human_ask_timeout_max == 1800
        assert cfg.human_ask_max_per_turn == 3
        assert cfg.human_ask_prompt_max_chars == 2000
        assert cfg.human_ask_max_options == 6
        assert cfg.human_ask_option_max_chars == 200
        assert cfg.human_ask_answer_max_chars == 4000
        assert cfg.human_ask_default_max_chars == 500

    def test_timeout_bounds_are_sane(self):
        cfg = config.AgentConfig()
        assert 0 < cfg.human_ask_timeout_min <= cfg.human_ask_timeout
        assert cfg.human_ask_timeout <= cfg.human_ask_timeout_max

    def test_kill_switch(self, monkeypatch):
        monkeypatch.setenv("DRA_HUMAN_ASK", "0")
        assert config.AgentConfig().human_ask_enabled is False
        monkeypatch.setenv("DRA_HUMAN_ASK", "false")
        assert config.AgentConfig().human_ask_enabled is False
        monkeypatch.setenv("DRA_HUMAN_ASK", "1")
        assert config.AgentConfig().human_ask_enabled is True
