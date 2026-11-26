"""Tests for message utilities and API kwargs builder."""

from unittest.mock import MagicMock

from agent.agent_loop import _build_api_kwargs, _get_reasoning_content, _message_to_dict
from core.config import DEEPSEEK_VISION_MODEL, TOOLS_DEFINITION


class TestMessageToDict:
    def test_plain_dict_passthrough(self):
        d = {"role": "user", "content": "hello"}
        assert _message_to_dict(d) == d

    def test_openai_message_with_content(self):
        msg = MagicMock()
        msg.role = "assistant"
        msg.content = "Hello world"
        # No reasoning_content or tool_calls
        del msg.reasoning_content
        del msg.tool_calls
        del msg.tool_call_id

        result = _message_to_dict(msg)
        assert result["role"] == "assistant"
        assert result["content"] == "Hello world"

    def test_openai_message_with_tool_calls(self):
        msg = MagicMock()
        msg.role = "assistant"
        msg.content = None
        msg.reasoning_content = ""

        tc = MagicMock()
        tc.id = "call_123"
        tc.type = "function"
        tc.function.name = "execute_bash"
        tc.function.arguments = '{"command": "ls"}'
        msg.tool_calls = [tc]

        result = _message_to_dict(msg)
        assert result["role"] == "assistant"
        assert len(result["tool_calls"]) == 1
        assert result["tool_calls"][0]["id"] == "call_123"
        assert result["tool_calls"][0]["function"]["name"] == "execute_bash"

    def test_tool_message_with_call_id(self):
        msg = MagicMock()
        msg.role = "tool"
        msg.content = '{"exit_code": 0}'
        msg.tool_call_id = "call_456"

        result = _message_to_dict(msg)
        assert result["role"] == "tool"
        assert result["tool_call_id"] == "call_456"

    def test_reasoning_content_preserved(self):
        msg = MagicMock()
        msg.role = "assistant"
        msg.content = "answer"
        msg.reasoning_content = "Let me think..."
        del msg.tool_calls

        result = _message_to_dict(msg)
        assert result["reasoning_content"] == "Let me think..."


class TestGetReasoningContent:
    def test_from_dict(self):
        msg = {"role": "assistant", "reasoning_content": "thinking..."}
        assert _get_reasoning_content(msg) == "thinking..."

    def test_from_dict_missing(self):
        msg = {"role": "assistant", "content": "hi"}
        assert _get_reasoning_content(msg) == ""

    def test_from_object(self):
        msg = MagicMock()
        msg.reasoning_content = "deep thought"
        assert _get_reasoning_content(msg) == "deep thought"

    def test_from_object_missing(self):
        msg = MagicMock()
        del msg.reasoning_content
        assert _get_reasoning_content(msg) == ""


class TestBuildApiKwargs:
    def test_basic_non_stream(self):
        messages = [{"role": "user", "content": "hi"}]
        kwargs = _build_api_kwargs(DEEPSEEK_VISION_MODEL, messages)

        assert kwargs["model"] == DEEPSEEK_VISION_MODEL
        assert kwargs["messages"] == messages
        assert kwargs["tools"] == TOOLS_DEFINITION
        assert "stream" not in kwargs

    def test_stream_enabled(self):
        kwargs = _build_api_kwargs(DEEPSEEK_VISION_MODEL, [], stream=True)
        assert kwargs["stream"] is True

    def test_max_tokens(self):
        kwargs = _build_api_kwargs(DEEPSEEK_VISION_MODEL, [], max_tokens=1000)
        assert kwargs["max_tokens"] == 1000

    # Each provider's spelling (config.thinking_kwargs) — the registry knows
    # both models whatever the deployment profile.
    def test_thinking_enabled_for_deepseek(self):
        kwargs = _build_api_kwargs(DEEPSEEK_VISION_MODEL, [], enable_thinking=True)
        assert kwargs["extra_body"] == {"thinking": {"type": "enabled"}}

    def test_thinking_disabled_for_deepseek(self):
        kwargs = _build_api_kwargs(DEEPSEEK_VISION_MODEL, [], enable_thinking=False)
        assert kwargs["extra_body"] == {"thinking": {"type": "disabled"}}

    def test_thinking_enabled_for_qwen(self, effort_model):
        kwargs = _build_api_kwargs(effort_model, [], enable_thinking=True)
        assert kwargs["extra_body"] == {"chat_template_kwargs": {"enable_thinking": True}}

    def test_thinking_disabled_for_qwen(self, effort_model):
        kwargs = _build_api_kwargs(effort_model, [], enable_thinking=False)
        assert kwargs["extra_body"] == {"chat_template_kwargs": {"enable_thinking": False}}

    def test_unregistered_model_no_extra_body(self):
        kwargs = _build_api_kwargs("some-other-provider-model", [], enable_thinking=True)
        assert "extra_body" not in kwargs

    def test_reasoning_effort_passed_for_a_model_with_the_knob(self, effort_model):
        kwargs = _build_api_kwargs(effort_model, [], enable_thinking=True,
                                   reasoning_effort="low")
        assert kwargs["reasoning_effort"] == "low"
        assert kwargs["extra_body"] == {"chat_template_kwargs": {"enable_thinking": True}}

    def test_reasoning_effort_absent_by_default(self, effort_model):
        kwargs = _build_api_kwargs(effort_model, [])
        assert "reasoning_effort" not in kwargs

    def test_reasoning_effort_omitted_when_thinking_off(self, effort_model):
        # No reasoning is generated with thinking off — the param would be
        # dead weight, and some servers reject the combination.
        kwargs = _build_api_kwargs(effort_model, [], enable_thinking=False,
                                   reasoning_effort="low")
        assert "reasoning_effort" not in kwargs

    def test_reasoning_effort_never_reaches_a_model_without_the_knob(self):
        assert "reasoning_effort" not in _build_api_kwargs(
            DEEPSEEK_VISION_MODEL, [], enable_thinking=True, reasoning_effort="low")
        assert "reasoning_effort" not in _build_api_kwargs(
            "some-other-provider-model", [], reasoning_effort="low")
