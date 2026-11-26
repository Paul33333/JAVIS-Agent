"""
Shared pytest fixtures for DeepResearchAgent tests.
Mocks e2b Sandbox, AsyncOpenAI, TavilyClient, and OSS at the boundary.
"""

import json
import os
import sys
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Test environment, applied at import time — BEFORE any app module is
# imported. Modules capture `config` when they are first imported (e.g.
# `from config import config` in agent_loop), so setting these only in a
# fixture is too late for them. And `config.py` calls `load_dotenv()`, which
# would otherwise pull the developer's real `.env` (live API keys, OSS
# credentials, bucket names) into every test run — tests then passed locally
# only because real keys were present, and failed on a clean checkout (CI).
#
# The same goes for runtime FILES, whose defaults are relative paths: run from
# the repository, a test that forgot its own DB opened the developer's real
# conversations.db (one ran a conversation delete against it and passed only
# because the tables were there). So the suite runs in a throwaway directory,
# and the default DB is one that cannot be opened: such a test fails loudly.
RUN_DIR = tempfile.mkdtemp(prefix="javis-tests-")
os.chdir(RUN_DIR)
NO_DB = os.path.join(RUN_DIR, "no-such-dir", "set-db.DB_PATH-in-the-test.db")

TEST_ENV = {
    "PYTHON_DOTENV_DISABLED": "1",
    # Every profile's model credentials, so the suite runs as any of them
    # (DRA_MODEL_PROFILE below).
    "deepseek_api_keys": "sk-test-deepseek-key",
    "DRA_MODEL_BASE_URL": "https://api.model.test/v1",
    "DRA_MODEL_API_KEY": "sk-test-generic-key",
    "DRA_MODEL_NAME": "generic-vision-model",
    "e2b_api_keys": "e2b-test-key-001,e2b-test-key-002",
    # The suite runs against the e2b code path whatever the developer's shell says.
    "DRA_SANDBOX_BACKEND": "e2b",
    "TAVILY_API_KEYS": "tvly-test-key",
    "DRA_API_KEYS": "test-api-auth-key",
    "bucket_name": "test-artifacts",
    "aliyun_AccessKey_ID": "",
    "aliyun_AccessKey_Secret": "",
    # Egress secrets would call the e2b API on the first sandbox; tests that
    # exercise them turn this on and stub the SDK themselves.
    "DRA_SANDBOX_SECRETS": "0",
    # A mocked failure must not sit through real backoff waits; the tests of
    # the retries themselves set a budget (tests/test_model_retry.py).
    "DRA_MODEL_RETRY_MAX_WAIT": "0",
    # Javis: never pop real desktop notifications from a test run on a Mac;
    # the tests of native_notify stub subprocess themselves.
    "JAVIS_NATIVE_NOTIFY": "0",
    # Javis Web Push: a run must never write a VAPID key into the checkout.
    # e2b workspaces: the suite's snapshot tests exercise DRA's per-turn OSS
    # path; the pause / resume path (javis.md §P3.27) is switched on by its
    # own tests (tests/test_e2b_persist.py).
    "DRA_E2B_PERSIST": "snapshot",
    # The owner's paused desktop (javis.md §P3.28) likewise: its own tests
    # (tests/test_desktop_persist.py) switch it on.
    "DRA_DESKTOP_PERSIST": "off",
    # Local previews (preview_store.py): never into the checkout.
    "JAVIS_PREVIEW_DIR": tempfile.mkdtemp(prefix="javis-previews-"),
    "JAVIS_HANDOVER_DIR": tempfile.mkdtemp(prefix="javis-handover-"),
    "JAVIS_VAPID_KEY_FILE": os.path.join(tempfile.mkdtemp(prefix="javis-test-"), "vapid.pem"),
}
try:
    from javis_private.profiles import TEST_ENV as _PRIVATE_TEST_ENV
    TEST_ENV.update(_PRIVATE_TEST_ENV)
except ModuleNotFoundError:
    pass  # a public checkout has no private profiles
os.environ.update(TEST_ENV)
# Which deployment profile the suite runs as (config.PROFILES). setdefault,
# not TEST_ENV: CI runs the suite once per profile by exporting it.
os.environ.setdefault("DRA_MODEL_PROFILE", "deepseek")


# ── Mock Message helper ──────────────────────────────────────────────────

def _make_mock_msg(role="assistant", content=None, reasoning="", tool_calls=None, tool_call_id=None):
    """Build a MagicMock that behaves like an OpenAI message object.

    Uses spec to prevent MagicMock auto-creating attributes on hasattr() checks.
    """
    msg = MagicMock(spec=["role", "content", "reasoning_content", "tool_calls", "tool_call_id"])
    msg.role = role
    msg.content = content
    msg.reasoning_content = reasoning
    msg.tool_calls = tool_calls
    msg.tool_call_id = tool_call_id
    return msg


@pytest.fixture
def effort_model(monkeypatch):
    """A registered model with a reasoning_effort knob and the `qwen` thinking
    switch, whatever profile the suite runs as."""
    from agent import agent_loop
    from core import config
    name = "test-effort-model"
    spec = config.ModelSpec(base_url="https://gateway.test/v1", api_key_env="deepseek_api_keys",
                            thinking_style="qwen", context_window=262_144,
                            reasoning_efforts=("low", "medium", "xhigh"), default_reasoning_effort="medium")
    for mod in (config, agent_loop):  # agent_loop holds the sets of an earlier import
        monkeypatch.setitem(mod.MODEL_SPECS, name, spec)
        monkeypatch.setattr(mod, "THINKING_MODELS", mod.THINKING_MODELS | {name})
    return name


# ── Mock Sandbox ──────────────────────────────────────────────────────────

@pytest.fixture
def mock_sandbox():
    """Mock e2b Sandbox — simulates bash execution and file operations."""
    sbx = MagicMock()
    sbx.sandbox_id = "mock-sandbox-001"

    run_result = MagicMock()
    run_result.exit_code = 0
    run_result.stdout = "mock stdout output"
    run_result.stderr = ""
    sbx.commands.run.return_value = run_result

    sbx.files.write.return_value = None
    sbx.files.read.return_value = b"mock file content"

    run_code_result = MagicMock()
    run_code_result.to_json.return_value = json.dumps({
        "results": [{"json": {}}],
    })
    sbx.run_code.return_value = run_code_result

    return sbx


# ── Mock AsyncOpenAI ─────────────────────────────────────────────────────

@pytest.fixture
def mock_async_openai():
    """Mock AsyncOpenAI client — returns canned responses."""
    client = MagicMock()
    client.with_options.return_value = client  # AgentLoop._model_request
    client.chat.completions.create = AsyncMock()
    return client


@pytest.fixture
def mock_sandbox_class(mock_sandbox):
    """Patch e2b_code_interpreter.Sandbox to return mock_sandbox."""
    with patch("sandbox.sandbox_manager.Sandbox", return_value=mock_sandbox):
        yield mock_sandbox


# ── Mock environment ─────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def mock_env(monkeypatch):
    """Ensure tests never read real environment variables, nor the real DB."""
    from core import db, login_limit
    monkeypatch.setattr(db, "DB_PATH", NO_DB)
    login_limit.reset()
    for key, value in TEST_ENV.items():
        monkeypatch.setenv(key, value)

    # Reload config AND sandbox_manager so they pick up test env vars
    import importlib

    from core import config
    from sandbox import sandbox_manager
    importlib.reload(config)
    importlib.reload(sandbox_manager)
    yield
    importlib.reload(config)
    importlib.reload(sandbox_manager)


# ── Common test data ─────────────────────────────────────────────────────

@pytest.fixture
def sample_history():
    return [
        {"role": "system", "content": "You are a helpful assistant."},
    ]


@pytest.fixture
def sample_question():
    return "What is quantum computing?"
